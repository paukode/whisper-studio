// Whisper Studio: thin native macOS shell.
//
// AppKit + WebKit app built from the Swift files in macapp/shell with
// swiftc (build_shell.sh, no xcodeproj). This file's responsibilities:
//   * spawn the bundled Python backend (Resources/backend, Resources/python)
//   * wait for /health, then show the SPA in a WKWebView
//   * forward mic-capture permission to the OS TCC prompt
//   * bridge native system/app audio capture to the page (NativeAudioCapture.swift)
//   * shut the backend down cleanly on quit (SIGTERM, then SIGKILL)

import AppKit
import Darwin
import Foundation
import WebKit

// MARK: - Port selection

/// Test-bind 127.0.0.1:port; true when the port is free to listen on.
/// SO_REUSEADDR is set so a socket lingering in TIME_WAIT from our own
/// previous run does not disqualify the port.
func portIsFree(_ portToTest: UInt16) -> Bool {
    let sock = socket(AF_INET, SOCK_STREAM, 0)
    guard sock >= 0 else { return false }
    defer { Darwin.close(sock) }

    var reuse: Int32 = 1
    setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &reuse, socklen_t(MemoryLayout<Int32>.size))

    var addr = sockaddr_in()
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = portToTest.bigEndian
    addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))

    let bindResult = withUnsafePointer(to: &addr) { ptr -> Int32 in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { saPtr in
            Darwin.bind(sock, saPtr, socklen_t(MemoryLayout<sockaddr_in>.size))
        }
    }
    return bindResult == 0
}

/// The app's fixed localhost port. WKWebView storage (localStorage,
/// IndexedDB) is keyed to the page origin http://127.0.0.1:<port>, so the
/// same port on every launch keeps every in-page preference. 41410 is not in
/// the IANA registry and sits below macOS's ephemeral range (49152+). The
/// source install uses 41430 (backend) and 41460 (Vite), so the two never
/// compete.
let preferredPort: UInt16 = 41410

/// How far from preferredPort the search may go, in each direction.
let portSearchSpan: UInt16 = 5

/// The preferred port when it is free, else the nearest free one: +1, -1,
/// +2, -2 and so on up to portSearchSpan. Nil when every port in the window
/// is busy; the caller stops with an error instead of picking a random one.
func choosePort() -> UInt16? {
    if portIsFree(preferredPort) { return preferredPort }
    for step in 1...portSearchSpan {
        if portIsFree(preferredPort + step) { return preferredPort + step }
        if portIsFree(preferredPort - step) { return preferredPort - step }
    }
    return nil
}

// MARK: - App delegate

final class AppDelegate: NSObject, NSApplicationDelegate, WKUIDelegate, WKNavigationDelegate {

    // Backend process state
    private var backend: Process?
    private var expectingBackendExit = false
    private var logFileHandle: FileHandle?

    // UI state
    private var splashWindow: NSWindow?
    private var mainWindow: NSWindow?
    private var webView: WKWebView?

    // Server location
    private var port: UInt16 = 0
    private var baseURL: URL?
    private var whisperHome = ""
    private var logsDir = ""
    private var logPath = ""
    private var healthDeadline = Date()

    // Retained so the sources stay armed for the app's lifetime.
    private var signalSources: [DispatchSourceSignal] = []

    // Native system/app audio capture bridge (Core Audio process taps).
    private let nativeAudioBridge = NativeAudioBridge()
    private let nativeMicBridge = NativeMicBridge()
    private let nativeTranslationBridge = NativeTranslationBridge()

    // Saves WKDownloads (exports, blob anchors with `download`) into
    // ~/Downloads and reports the result to the page (DownloadHandler.swift).
    private let downloadHandler = DownloadHandler()

    // Opens artifact HTML in the user's default browser on request
    // (ExternalHTMLBridge.swift), window.open() cannot reach outside the
    // native shell on its own.
    private let externalHTMLBridge = ExternalHTMLBridge()

    // View > Actual Size / Zoom In / Zoom Out for the whole page, remembered
    // across launches (PageZoom.swift).
    private let pageZoom = PageZoom()

    // MARK: Lifecycle

    /// A raw SIGTERM/SIGINT (logout, `kill`) skips AppKit's terminate flow, so
    /// applicationWillTerminate would never run and the backend (plus any
    /// llama-server under it) would be orphaned. Route both signals into the
    /// normal quit path instead.
    private func installSignalHandlers() {
        for sig in [SIGTERM, SIGINT] {
            signal(sig, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            source.setEventHandler { NSApp.terminate(nil) }
            source.resume()
            signalSources.append(source)
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        installSignalHandlers()
        buildMainMenu()

        guard let resourcesURL = Bundle.main.resourceURL else {
            fatalStartupAlert("The application bundle has no Resources directory.")
            return
        }
        let pythonBin = resourcesURL.appendingPathComponent("python/bin/python3")
        let backendDir = resourcesURL.appendingPathComponent("backend")
        let binDir = resourcesURL.appendingPathComponent("bin")

        // WHISPER_HOME: honour a pre-set env var (testing), else Application Support.
        let env = ProcessInfo.processInfo.environment
        if let preset = env["WHISPER_HOME"], !preset.isEmpty {
            whisperHome = (preset as NSString).expandingTildeInPath
        } else {
            whisperHome = NSHomeDirectory() + "/Library/Application Support/WhisperStudio"
        }
        logsDir = whisperHome + "/logs"
        logPath = logsDir + "/backend.log"
        do {
            try FileManager.default.createDirectory(
                atPath: logsDir, withIntermediateDirectories: true)
        } catch {
            fatalStartupAlert("Could not create \(logsDir): \(error.localizedDescription)")
            return
        }

        guard FileManager.default.isExecutableFile(atPath: pythonBin.path) else {
            fatalStartupAlert("Bundled Python runtime is missing at:\n\(pythonBin.path)")
            return
        }
        guard FileManager.default.fileExists(atPath: backendDir.path) else {
            fatalStartupAlert("Bundled backend is missing at:\n\(backendDir.path)")
            return
        }

        guard let freePort = choosePort() else {
            fatalStartupAlert(
                "Ports \(preferredPort - portSearchSpan) to \(preferredPort + portSearchSpan) on 127.0.0.1 are all in use. Quit the program that holds them, then open Whisper Studio again.")
            return
        }
        port = freePort
        baseURL = URL(string: "http://127.0.0.1:\(port)/")

        showSplash()

        do {
            try startBackend(pythonBin: pythonBin, backendDir: backendDir, binDir: binDir)
        } catch {
            fatalStartupAlert("Failed to launch the backend: \(error.localizedDescription)")
            return
        }

        healthDeadline = Date().addingTimeInterval(120)
        pollHealth()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        nativeAudioBridge.shutdown()
        nativeMicBridge.shutdown()
        shutdownBackend()
    }

    // MARK: Backend process

    private func startBackend(pythonBin: URL, backendDir: URL, binDir: URL) throws {
        // Log file: append, with a launch timestamp line.
        if !FileManager.default.fileExists(atPath: logPath) {
            FileManager.default.createFile(atPath: logPath, contents: nil)
        }
        let handle = FileHandle(forWritingAtPath: logPath)
        if let handle = handle {
            handle.seekToEndOfFile()
            let stamp = ISO8601DateFormatter().string(from: Date())
            if let line = "\n===== Whisper Studio launch \(stamp), port \(port) =====\n"
                .data(using: .utf8)
            {
                handle.write(line)
            }
        }
        logFileHandle = handle

        var procEnv = ProcessInfo.processInfo.environment
        procEnv["HOST"] = "127.0.0.1"
        procEnv["PORT"] = String(port)
        procEnv["WHISPER_HOME"] = whisperHome
        procEnv["WHISPER_BIN_DIR"] = binDir.path
        procEnv["WHISPER_LLAMA_SERVER_PATH"] = binDir.appendingPathComponent("llama-server").path
        procEnv["WHISPER_FFMPEG_PATH"] = binDir.appendingPathComponent("ffmpeg").path
        procEnv["WHISPER_FFPROBE_PATH"] = binDir.appendingPathComponent("ffprobe").path
        procEnv["WHISPER_NODE_PATH"] = binDir.appendingPathComponent("node").path
        // Live Preview: Playwright resolves its Chromium builds from this
        // directory (bundled at Resources/pw-browsers by build_app.sh), so the
        // feature needs no runtime download. Subprocesses inherit it.
        if let resources = Bundle.main.resourceURL {
            procEnv["PLAYWRIGHT_BROWSERS_PATH"] =
                resources.appendingPathComponent("pw-browsers").path
        }
        // Lets the backend notice when the shell dies without any signal at
        // all (SIGKILL, crash) and shut itself down instead of lingering.
        procEnv["WHISPER_PARENT_PID"] = String(ProcessInfo.processInfo.processIdentifier)
        let inheritedPath = procEnv["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        procEnv["PATH"] = binDir.path + ":" + inheritedPath
        procEnv["PYTHONUNBUFFERED"] = "1"
        // Bytecode caches must never land inside the signed bundle, a single
        // .pyc write after signing invalidates the whole app seal. They are
        // pure machine noise, so they go to ~/Library/Caches (regenerated on
        // demand), keeping the app-support folder to storage/ and logs/.
        let cacheDir = FileManager.default.urls(
            for: .cachesDirectory, in: .userDomainMask
        )[0].appendingPathComponent("WhisperStudio/pycache").path
        procEnv["PYTHONPYCACHEPREFIX"] = cacheDir

        let proc = Process()
        proc.executableURL = pythonBin
        proc.arguments = ["-m", "server.main"]
        proc.currentDirectoryURL = backendDir
        proc.environment = procEnv
        if let handle = handle {
            proc.standardOutput = handle
            proc.standardError = handle
        }
        proc.terminationHandler = { [weak self] finished in
            let status = finished.terminationStatus
            DispatchQueue.main.async {
                guard let self = self, !self.expectingBackendExit else { return }
                self.backendDied(status: status)
            }
        }

        try proc.run()
        backend = proc
    }

    private func shutdownBackend() {
        guard let proc = backend, proc.isRunning else { return }
        expectingBackendExit = true
        proc.terminate()  // SIGTERM
        let deadline = Date().addingTimeInterval(15)
        while proc.isRunning && Date() < deadline {
            usleep(100_000)
        }
        if proc.isRunning {
            kill(proc.processIdentifier, SIGKILL)
        }
        logFileHandle?.closeFile()
        logFileHandle = nil
    }

    private func backendDied(status: Int32) {
        let alert = NSAlert()
        alert.alertStyle = .critical
        alert.messageText = "Whisper Studio backend quit unexpectedly"
        alert.informativeText =
            "The backend process exited with status \(status).\n\nLog file:\n\(logPath)"
        alert.addButton(withTitle: "Quit")
        alert.addButton(withTitle: "Show Logs")
        let response = alert.runModal()
        if response == .alertSecondButtonReturn {
            revealLogs()
        }
        expectingBackendExit = true
        NSApp.terminate(nil)
    }

    // MARK: Health polling

    private func pollHealth() {
        guard let baseURL = baseURL else { return }
        var request = URLRequest(url: baseURL.appendingPathComponent("health"))
        request.timeoutInterval = 2
        let task = URLSession.shared.dataTask(with: request) { [weak self] _, response, _ in
            DispatchQueue.main.async {
                guard let self = self else { return }
                if let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) {
                    self.showMainWindow()
                } else if Date() >= self.healthDeadline {
                    self.startupTimedOut()
                } else {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                        self.pollHealth()
                    }
                }
            }
        }
        task.resume()
    }

    private func startupTimedOut() {
        splashWindow?.close()
        splashWindow = nil
        let alert = NSAlert()
        alert.alertStyle = .critical
        alert.messageText = "Whisper Studio did not start"
        alert.informativeText =
            "The backend did not answer on http://127.0.0.1:\(port)/health within 120 seconds."
            + "\n\nLog file:\n\(logPath)"
        alert.addButton(withTitle: "Quit")
        alert.addButton(withTitle: "Show Logs")
        let response = alert.runModal()
        if response == .alertSecondButtonReturn {
            revealLogs()
        }
        NSApp.terminate(nil)
    }

    // MARK: Windows

    private func showSplash() {
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 380, height: 110),
            styleMask: [.titled],
            backing: .buffered,
            defer: false)
        window.isReleasedWhenClosed = false
        window.title = "Whisper Studio"

        let spinner = NSProgressIndicator()
        spinner.style = .spinning
        spinner.controlSize = .regular
        spinner.translatesAutoresizingMaskIntoConstraints = false
        spinner.widthAnchor.constraint(equalToConstant: 28).isActive = true
        spinner.heightAnchor.constraint(equalToConstant: 28).isActive = true
        spinner.startAnimation(nil)

        let label = NSTextField(labelWithString: "Starting Whisper Studio…")
        label.font = NSFont.systemFont(ofSize: 14)

        let stack = NSStackView(views: [spinner, label])
        stack.orientation = .horizontal
        stack.alignment = .centerY
        stack.spacing = 12
        stack.edgeInsets = NSEdgeInsets(top: 30, left: 30, bottom: 30, right: 30)
        window.contentView = stack

        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        splashWindow = window
    }

    /// The app's page canvas in each system appearance: light #eef0f7,
    /// dark #14132a (keep in step with --bg-primary in themes.css).
    private static let pageCanvasColor = NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(srgbRed: 0x14 / 255, green: 0x13 / 255, blue: 0x2a / 255, alpha: 1)
            : NSColor(srgbRed: 0xee / 255, green: 0xf0 / 255, blue: 0xf7 / 255, alpha: 1)
    }

    /// Clears WebKit's HTTP caches once after the app changes (an update or
    /// a rebuild), then calls `done`. The page keeps one origin across
    /// launches (fixed port), so a cache written by the previous build
    /// could serve its page and stylesheets. Local storage (the chosen
    /// theme, layout) is kept.
    private func clearWebCacheIfAppChanged(_ done: @escaping () -> Void) {
        let key = "WebCacheBuildStamp"
        let info = Bundle.main.infoDictionary
        let version = (info?["CFBundleShortVersionString"] as? String ?? "")
            + "+" + (info?["CFBundleVersion"] as? String ?? "")
        let plist = Bundle.main.bundleURL.appendingPathComponent("Contents/Info.plist")
        let modified = (try? FileManager.default.attributesOfItem(atPath: plist.path))?[
            .modificationDate] as? Date
        let build = "\(version)@\(Int(modified?.timeIntervalSince1970 ?? 0))"
        guard UserDefaults.standard.string(forKey: key) != build else {
            done()
            return
        }
        let caches: Set<String> = [
            WKWebsiteDataTypeDiskCache, WKWebsiteDataTypeMemoryCache, WKWebsiteDataTypeFetchCache,
        ]
        WKWebsiteDataStore.default().removeData(ofTypes: caches, modifiedSince: .distantPast) {
            UserDefaults.standard.set(build, forKey: key)
            done()
        }
    }

    private func showMainWindow() {
        guard mainWindow == nil, let baseURL = baseURL else { return }

        let config = WKWebViewConfiguration()
        config.mediaTypesRequiringUserActionForPlayback = []
        // Native audio bridge: availability marker (documentStart user script)
        // plus the "nativeAudio" message handler.
        nativeAudioBridge.install(into: config)
        nativeMicBridge.install(into: config)
        nativeTranslationBridge.install(into: config)
        externalHTMLBridge.install(into: config)

        let view = WKWebView(
            frame: NSRect(x: 0, y: 0, width: 1440, height: 900), configuration: config)
        nativeAudioBridge.webView = view
        nativeMicBridge.webView = view
        nativeTranslationBridge.webView = view
        downloadHandler.webView = view
        pageZoom.webView = view
        view.uiDelegate = self
        view.navigationDelegate = self
        view.allowsBackForwardNavigationGestures = true
        // The page canvas color (--bg-primary in static/modules/themes.css),
        // shown before the first paint and past the page edges, so opening
        // the window never flashes white in dark mode.
        view.underPageBackgroundColor = Self.pageCanvasColor

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1440, height: 900),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false)
        window.isReleasedWhenClosed = false
        window.title = "Whisper Studio"
        window.contentMinSize = NSSize(width: 1000, height: 700)
        window.backgroundColor = Self.pageCanvasColor
        window.contentView = TitleBar.install(window: window, webView: view)
        window.center()
        window.setFrameAutosaveName("WhisperStudioMainWindow")

        clearWebCacheIfAppChanged { view.load(URLRequest(url: baseURL)) }

        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        mainWindow = window
        webView = view

        splashWindow?.close()
        splashWindow = nil
    }

    // MARK: Menu

    private func buildMainMenu() {
        let mainMenu = NSMenu()

        // Application menu
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(
            withTitle: "About Whisper Studio",
            action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)),
            keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(
            withTitle: "Hide Whisper Studio",
            action: #selector(NSApplication.hide(_:)),
            keyEquivalent: "h")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(
            withTitle: "Quit Whisper Studio",
            action: #selector(NSApplication.terminate(_:)),
            keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        // Edit menu, required so the web view keeps standard keyboard shortcuts.
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(
            withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(
            withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        // View menu
        let viewItem = NSMenuItem()
        let viewMenu = NSMenu(title: "View")
        viewMenu.addItem(
            withTitle: "Reload", action: #selector(AppDelegate.reloadPage(_:)), keyEquivalent: "r")
        viewMenu.addItem(NSMenuItem.separator())
        for zoomItem in pageZoom.menuItems() {
            viewMenu.addItem(zoomItem)
        }
        viewItem.submenu = viewMenu
        mainMenu.addItem(viewItem)

        // Whisper Studio menu
        let studioItem = NSMenuItem()
        let studioMenu = NSMenu(title: "Whisper Studio")
        studioMenu.addItem(
            withTitle: "Check for Updates\u{2026}",
            action: #selector(AppDelegate.checkForUpdates(_:)),
            keyEquivalent: "")
        studioMenu.addItem(NSMenuItem.separator())
        studioMenu.addItem(
            withTitle: "Open in Browser",
            action: #selector(AppDelegate.openInBrowser(_:)),
            keyEquivalent: "")
        studioMenu.addItem(
            withTitle: "Show Logs",
            action: #selector(AppDelegate.showLogs(_:)),
            keyEquivalent: "")
        studioItem.submenu = studioMenu
        mainMenu.addItem(studioItem)

        NSApp.mainMenu = mainMenu
    }

    @objc func reloadPage(_ sender: Any?) {
        webView?.reload()
    }

    /// Asks the page to check GitHub for a newer release now, past the
    /// backend's cache (src/components/common/UpdateNotice.tsx listens for
    /// the event). The page shows the Update notice or a toast with the answer.
    @objc func checkForUpdates(_ sender: Any?) {
        NSApp.activate(ignoringOtherApps: true)
        webView?.window?.makeKeyAndOrderFront(nil)
        webView?.evaluateJavaScript(
            "window.dispatchEvent(new Event('ws-check-for-updates'))", completionHandler: nil)
    }

    @objc func openInBrowser(_ sender: Any?) {
        guard let url = webView?.url ?? baseURL else { return }
        NSWorkspace.shared.open(url)
    }

    @objc func showLogs(_ sender: Any?) {
        revealLogs()
    }

    private func revealLogs() {
        let logURL = URL(fileURLWithPath: logPath)
        if FileManager.default.fileExists(atPath: logPath) {
            NSWorkspace.shared.activateFileViewerSelecting([logURL])
        } else {
            NSWorkspace.shared.open(URL(fileURLWithPath: logsDir))
        }
    }

    // MARK: WKUIDelegate

    func webView(
        _ webView: WKWebView,
        requestMediaCapturePermissionFor origin: WKSecurityOrigin,
        initiatedByFrame frame: WKFrameInfo,
        type: WKMediaCaptureType,
        decisionHandler: @escaping (WKPermissionDecision) -> Void
    ) {
        // Grant at the WebKit layer; the OS-level TCC microphone prompt still applies.
        decisionHandler(.grant)
    }

    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        // target=_blank and window.open: hand real web links to the default
        // browser. blob:/data:/about: URLs are in-page content the external
        // browser cannot resolve (a blob: URL only means something inside
        // this web view), never leak those out of the app.
        if let url = navigationAction.request.url,
            let scheme = url.scheme?.lowercased(),
            ["http", "https", "mailto", "tel"].contains(scheme)
        {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    /// HTML file/folder inputs (<input type="file">, and webkitdirectory) do
    /// nothing in a WKWebView unless the app presents the picker itself. Bridge
    /// them to a native NSOpenPanel so "Choose folder…", the plugin .py upload,
    /// and any other file input actually open. `allowsDirectories` is set by
    /// WebKit when the input carries `webkitdirectory`.
    func webView(
        _ webView: WKWebView,
        runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping ([URL]?) -> Void
    ) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        // When directories are allowed, only offer directories (folder skills);
        // otherwise only files (e.g. a plugin .py). Never both, to match intent.
        panel.canChooseFiles = !parameters.allowsDirectories
        panel.resolvesAliases = true
        panel.begin { response in
            completionHandler(response == .OK ? panel.urls : nil)
        }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping () -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "Whisper Studio"
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.runModal()
        completionHandler()
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "Whisper Studio"
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptTextInputPanelWithPrompt prompt: String,
        defaultText: String?,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (String?) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "Whisper Studio"
        alert.informativeText = prompt
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        if alert.runModal() == .alertFirstButtonReturn {
            completionHandler(field.stringValue)
        } else {
            completionHandler(nil)
        }
    }

    // MARK: WKNavigationDelegate

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        // Anchor clicks carrying the `download` attribute (every export in
        // the SPA goes through src/utils/downloadFile.ts) mark the action
        // shouldPerformDownload. WKWebView has no default download handling,
        // so without this the web view would NAVIGATE to the blob and render
        // raw markdown over the app. Route it into a WKDownload instead.
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        let scheme = url.scheme?.lowercased() ?? ""
        if scheme == "http" || scheme == "https" {
            let host = url.host?.lowercased() ?? ""
            let localHosts: Set<String> = ["127.0.0.1", "localhost", "::1", "[::1]"]
            if !localHosts.contains(host) {
                NSWorkspace.shared.open(url)
                decisionHandler(.cancel)
                return
            }
        } else if scheme == "mailto" || scheme == "tel" {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        // Everything else, including blob:/data: navigations that are NOT
        // downloads, stays inside the web view; nothing but real web links
        // is ever handed to the external browser.
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        // Server-driven downloads: a response the web view cannot render
        // (e.g. a zip) or an explicit Content-Disposition attachment (e.g.
        // /api/costs/export) must become a WKDownload, not a navigation.
        if !navigationResponse.canShowMIMEType {
            decisionHandler(.download)
            return
        }
        if let http = navigationResponse.response as? HTTPURLResponse,
            let disposition = http.value(forHTTPHeaderField: "Content-Disposition"),
            disposition.lowercased().contains("attachment")
        {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload
    ) {
        downloadHandler.attach(download)
    }

    func webView(
        _ webView: WKWebView, navigationResponse: WKNavigationResponse,
        didBecome download: WKDownload
    ) {
        downloadHandler.attach(download)
    }

    // MARK: Fatal startup errors

    private func fatalStartupAlert(_ message: String) {
        splashWindow?.close()
        splashWindow = nil
        let alert = NSAlert()
        alert.alertStyle = .critical
        alert.messageText = "Whisper Studio failed to start"
        alert.informativeText = message
        alert.addButton(withTitle: "Quit")
        alert.runModal()
        NSApp.terminate(nil)
    }
}

// MARK: - Entry point

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
