// Whisper Studio: the menu bar.
//
// Whisper Studio, File, Edit, View, Record, Window and Help. Most items act
// on the page, so the menu and the page talk through a small bridge:
//
//   shell -> page: window.dispatchEvent(new CustomEvent('ws-menu',
//                  { detail: { action, arg } }))
//                  (src/services/appMenuBridge.ts lists the actions)
//   page -> shell: window.webkit.messageHandlers.appMenu.postMessage(state)
//                  (src/hooks/useAppMenu.ts sends it when it changes)
//
// The state (PageMenuState.swift) says which panes show and which ones the
// page can show now, the folders of the session pane, the session in view,
// the recording and its sources, and the checked entry of each choice list
// (theme, transcription model, translation, speakers). validateMenuItem reads
// it when a menu opens, so "Show Sidebar" turns into "Hide Sidebar",
// "Start Recording" into "Stop Recording", and an item the page cannot do
// now is dimmed. The page also sends the entries of the choice lists, so a
// label lives in one place.
//
// A key equivalent here reaches the page first: WKWebView hands a key the
// page did not consume back to the menu. So Cmd K, Cmd B, Cmd comma and
// Ctrl backtick keep their page handlers, and the menu only shows them.

import AppKit
import WebKit

/// The web addresses the Help menu and the About window open.
enum AppLinks {
    static let documentation = URL(string: "https://mlonaws.com/whisper-studio")!
    static let repository = URL(string: "https://github.com/paukode/whisper-studio")!
    static let latestRelease = repository.appendingPathComponent("releases/latest")
    static let releases = repository.appendingPathComponent("releases")
    static let newIssue = repository.appendingPathComponent("issues/new")
}

/// A menu item that sends an action to the page.
final class PageMenuItem: NSMenuItem {
    /// The ws-menu action name.
    var pageAction = ""
    /// Its argument (a folder, an export format, a choice value, a docs page).
    var pageArg = ""
    /// Show/Hide toggle for this pane key; the title is built from `noun`.
    var pane: String?
    var noun = ""
    /// Dimmed while no session is open.
    var needsSession = false
    /// Checked while the page's choice of this list equals `pageArg`.
    var choiceKey: String?
    /// Dimmed whatever the state (a choice the page marks unavailable).
    var alwaysDisabled = false
    /// Rules on the page state: the title, the check mark, and when the item
    /// can be used. Nil keeps the item as built.
    var titleRule: ((PageMenuState) -> String)?
    var checkRule: ((PageMenuState) -> Bool)?
    var enableRule: ((PageMenuState) -> Bool)?
}

final class AppMenu: NSObject, NSMenuItemValidation, WKScriptMessageHandler {

    static let messageHandlerName = "appMenu"
    static let pageEvent = "ws-menu"

    weak var webView: WKWebView?
    /// Shows the backend log in Finder (owned by the app delegate).
    var revealLogs: () -> Void = {}

    private let pageZoom: PageZoom
    private var state = PageMenuState()
    private let folderMenu = NSMenu(title: "New Session in Folder")
    private let chooseFolderItem: PageMenuItem
    private let audioSourceMenu = NSMenu(title: "Audio Source")
    /// The submenus built from the page's choice lists, by list key, with
    /// the ws-menu action each entry sends.
    private var choiceMenus: [String: (menu: NSMenu, action: String)] = [:]
    private lazy var aboutWindow = AboutWindowController()

    init(pageZoom: PageZoom) {
        self.pageZoom = pageZoom
        chooseFolderItem = PageMenuItem(
            title: "Choose Folder\u{2026}", action: nil, keyEquivalent: "o")
        super.init()
        chooseFolderItem.action = #selector(sendToPage(_:))
        chooseFolderItem.target = self
        chooseFolderItem.keyEquivalentModifierMask = [.command, .shift]
        chooseFolderItem.pageAction = "new-session-choose"
        rebuildFolderMenu()
        rebuildAudioSourceMenu()
    }

    /// Register the page -> shell handler. Call before creating the WKWebView.
    func install(into configuration: WKWebViewConfiguration) {
        configuration.userContentController.add(self, name: Self.messageHandlerName)
    }

    func userContentController(
        _ userContentController: WKUserContentController, didReceive message: WKScriptMessage
    ) {
        guard message.name == Self.messageHandlerName, message.frameInfo.isMainFrame else { return }
        let next = PageMenuState(message: message.body)
        let previous = state
        state = next
        if next.folders != previous.folders { rebuildFolderMenu() }
        if next.sources.app != previous.sources.app { rebuildAudioSourceMenu() }
        for (key, entry) in choiceMenus where next.lists[key] != previous.lists[key] {
            fillChoiceMenu(entry.menu, key: key, action: entry.action)
        }
    }

    // MARK: Building

    func build() -> NSMenu {
        // One window, no tabs: keeps "Show Tab Bar" out of the View menu.
        NSWindow.allowsAutomaticWindowTabbing = false

        let main = NSMenu()
        main.addItem(submenu(appMenu()))
        main.addItem(submenu(fileMenu()))
        main.addItem(submenu(editMenu()))
        main.addItem(submenu(viewMenu()))
        main.addItem(submenu(recordMenu()))
        let window = windowMenu()
        main.addItem(submenu(window))
        let help = helpMenu()
        main.addItem(submenu(help))
        NSApp.windowsMenu = window
        NSApp.helpMenu = help
        return main
    }

    private func submenu(_ menu: NSMenu) -> NSMenuItem {
        let item = NSMenuItem(title: menu.title, action: nil, keyEquivalent: "")
        item.submenu = menu
        return item
    }

    private func appMenu() -> NSMenu {
        let menu = NSMenu(title: "Whisper Studio")
        menu.addItem(native("About Whisper Studio", #selector(showAbout(_:))))
        menu.addItem(native("Check for Updates\u{2026}", #selector(checkForUpdates(_:))))
        menu.addItem(.separator())
        menu.addItem(page("Settings\u{2026}", "settings", key: ","))
        menu.addItem(.separator())
        menu.addItem(
            withTitle: "Hide Whisper Studio", action: #selector(NSApplication.hide(_:)),
            keyEquivalent: "h")
        let hideOthers = menu.addItem(
            withTitle: "Hide Others",
            action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        menu.addItem(
            withTitle: "Show All", action: #selector(NSApplication.unhideAllApplications(_:)),
            keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(
            withTitle: "Quit Whisper Studio", action: #selector(NSApplication.terminate(_:)),
            keyEquivalent: "q")
        return menu
    }

    private func fileMenu() -> NSMenu {
        let menu = NSMenu(title: "File")
        menu.addItem(page("New Session", "new-session", key: "n"))
        let inFolder = NSMenuItem(title: "New Session in Folder", action: nil, keyEquivalent: "")
        inFolder.submenu = folderMenu
        menu.addItem(inFolder)
        menu.addItem(.separator())
        menu.addItem(page("Import Sessions\u{2026}", "import-sessions"))
        let export = NSMenuItem(title: "Export Session", action: nil, keyEquivalent: "")
        let exportMenu = NSMenu(title: "Export Session")
        for (title, format) in [
            ("Conversation + Transcript (.md)", "combined-md"),
            ("Conversation (.txt)", "conversation-txt"),
            ("Transcript (.txt)", "transcript-txt"),
            ("Portable Backup (.jsonl)", "portable"),
        ] {
            exportMenu.addItem(page(title, "export-session", arg: format, needsSession: true))
        }
        export.submenu = exportMenu
        menu.addItem(export)
        menu.addItem(.separator())
        menu.addItem(page("Rename Session\u{2026}", "rename-session", needsSession: true))
        menu.addItem(page("Branch Session", "branch-session", needsSession: true))
        let archive = page("Archive Session", "archive-session", needsSession: true)
        archive.titleRule = { $0.sessionArchived ? "Unarchive Session" : "Archive Session" }
        menu.addItem(archive)
        menu.addItem(.separator())
        // No Cmd W: the app quits when its one window closes, so a stray
        // Cmd W would end a running recording.
        menu.addItem(
            withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)),
            keyEquivalent: "")
        return menu
    }

    /// The folders of the session pane, then Choose Folder (kept as one item
    /// so its key equivalent always works).
    private func rebuildFolderMenu() {
        folderMenu.removeAllItems()
        for folder in state.folders {
            let item = page(folder.name, "new-session", arg: folder.path)
            item.toolTip = folder.path
            folderMenu.addItem(item)
        }
        if !state.folders.isEmpty { folderMenu.addItem(.separator()) }
        folderMenu.addItem(chooseFolderItem)
    }

    private func editMenu() -> NSMenu {
        // Required so the web view keeps the standard editing shortcuts.
        let menu = NSMenu(title: "Edit")
        menu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        menu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        menu.addItem(.separator())
        menu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        menu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        menu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        menu.addItem(
            withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        return menu
    }

    private func viewMenu() -> NSMenu {
        let menu = NSMenu(title: "View")
        menu.addItem(page("Command Palette\u{2026}", "command-palette", key: "k"))
        menu.addItem(.separator())
        menu.addItem(toggle("Sidebar", pane: "sidebar", key: "b"))
        menu.addItem(toggle("Workspace", pane: "workspace"))
        let terminal = toggle("Terminal", pane: "terminal", key: "`")
        terminal.keyEquivalentModifierMask = [.control]
        menu.addItem(terminal)
        menu.addItem(toggle("Background Tasks", pane: "tasks"))
        menu.addItem(toggle("Documentation", pane: "docs"))
        menu.addItem(toggle("Live Preview", pane: "live"))
        menu.addItem(.separator())
        let theme = NSMenuItem(title: "Theme", action: nil, keyEquivalent: "")
        let themeMenu = NSMenu(title: "Theme")
        for (title, key) in [("System", "auto"), ("Light", "light"), ("Dark", "dark")] {
            let item = page(title, "theme", arg: key)
            item.choiceKey = "theme"
            themeMenu.addItem(item)
        }
        themeMenu.addItem(.separator())
        themeMenu.addItem(page("More Themes\u{2026}", "settings", arg: "appearance"))
        theme.submenu = themeMenu
        menu.addItem(theme)
        menu.addItem(.separator())
        for zoomItem in pageZoom.menuItems() {
            menu.addItem(zoomItem)
        }
        menu.addItem(.separator())
        menu.addItem(native("Reload", #selector(reloadPage(_:)), key: "r"))
        let fullScreen = menu.addItem(
            withTitle: "Enter Full Screen", action: #selector(NSWindow.toggleFullScreen(_:)),
            keyEquivalent: "f")
        fullScreen.keyEquivalentModifierMask = [.command, .control]
        return menu
    }

    private func recordMenu() -> NSMenu {
        let menu = NSMenu(title: "Record")
        let record = page("Start Recording", "toggle-recording", key: "r")
        record.keyEquivalentModifierMask = [.command, .shift]
        record.titleRule = { $0.recording.here ? "Stop Recording" : "Start Recording" }
        // One take at a time: another session's take must stop first.
        record.enableRule = { !$0.recording.elsewhere }
        menu.addItem(record)
        let goTo = page("Go to Recording", "go-to-recording")
        goTo.enableRule = { $0.recording.elsewhere }
        menu.addItem(goTo)
        menu.addItem(.separator())
        menu.addItem(toggle("Transcript", pane: "transcript"))
        menu.addItem(.separator())
        let sources = NSMenuItem(title: "Audio Source", action: nil, keyEquivalent: "")
        sources.submenu = audioSourceMenu
        menu.addItem(sources)
        menu.addItem(choiceSubmenu("Transcription Model", key: "model", action: "transcription-model"))
        menu.addItem(choiceSubmenu("Translation", key: "translate", action: "translation"))
        menu.addItem(choiceSubmenu("Translation Language", key: "target", action: "translate-target"))
        menu.addItem(choiceSubmenu("Speakers", key: "speakers", action: "speakers"))
        menu.addItem(.separator())
        let clear = page("Clear Transcript", "clear-transcript")
        clear.enableRule = { $0.hasTranscript }
        menu.addItem(clear)
        return menu
    }

    /// The mic, system audio, the app whose audio is armed (to turn it off),
    /// and Choose App Audio, which opens the header's source list with the
    /// apps that play audio now. A take keeps its sources until it stops.
    private func rebuildAudioSourceMenu() {
        audioSourceMenu.removeAllItems()
        let mic = page("Microphone", "toggle-mic")
        mic.checkRule = { $0.sources.mic }
        // The mic goes off only while a Mac audio source stands in for it.
        mic.enableRule = { $0.sources.micToggleable && !$0.sources.locked }
        audioSourceMenu.addItem(mic)
        let system = page("System Audio", "toggle-system-audio")
        system.checkRule = { $0.sources.systemAudio }
        system.enableRule = { !$0.sources.locked }
        audioSourceMenu.addItem(system)
        if !state.sources.app.isEmpty {
            let app = page(state.sources.app, "clear-app-audio")
            app.state = .on
            app.toolTip = "Select to stop the capture of this app"
            app.enableRule = { !$0.sources.locked }
            audioSourceMenu.addItem(app)
        }
        audioSourceMenu.addItem(.separator())
        audioSourceMenu.addItem(page("Choose App Audio\u{2026}", "open-audio-sources"))
    }

    /// A submenu whose entries come from the page's choice list `key`.
    private func choiceSubmenu(_ title: String, key: String, action: String) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        let menu = NSMenu(title: title)
        choiceMenus[key] = (menu, action)
        fillChoiceMenu(menu, key: key, action: action)
        item.submenu = menu
        return item
    }

    private func fillChoiceMenu(_ menu: NSMenu, key: String, action: String) {
        menu.removeAllItems()
        let entries = state.lists[key] ?? []
        if entries.isEmpty {
            // Before the page reports: one dimmed line, not an empty submenu.
            let waiting = page("Not Available", action)
            waiting.alwaysDisabled = true
            menu.addItem(waiting)
            return
        }
        for entry in entries {
            let item = page(entry.label, action, arg: entry.value)
            item.choiceKey = key
            item.alwaysDisabled = entry.disabled
            if key == "target" {
                // A language means nothing while the translation is off.
                item.enableRule = { $0.choices["translate"] != "off" }
            }
            menu.addItem(item)
        }
    }

    private func windowMenu() -> NSMenu {
        let menu = NSMenu(title: "Window")
        menu.addItem(
            withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)),
            keyEquivalent: "m")
        menu.addItem(
            withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(
            withTitle: "Bring All to Front", action: #selector(NSApplication.arrangeInFront(_:)),
            keyEquivalent: "")
        return menu
    }

    private func helpMenu() -> NSMenu {
        let menu = NSMenu(title: "Help")
        menu.addItem(link("Whisper Studio Documentation", AppLinks.documentation))
        menu.addItem(page("Keyboard Shortcuts", "docs", arg: "ref-shortcuts.html", key: "/"))
        menu.addItem(page("Slash Commands", "docs", arg: "ref-slash-commands.html"))
        menu.addItem(.separator())
        menu.addItem(link("What\u{2019}s New", AppLinks.latestRelease))
        menu.addItem(link("All Releases", AppLinks.releases))
        menu.addItem(.separator())
        let troubleshooting = NSMenuItem(title: "Troubleshooting", action: nil, keyEquivalent: "")
        let troubleshootingMenu = NSMenu(title: "Troubleshooting")
        troubleshootingMenu.addItem(native("Show Logs", #selector(showLogs(_:))))
        troubleshootingMenu.addItem(native("Open in Browser", #selector(openInBrowser(_:))))
        troubleshooting.submenu = troubleshootingMenu
        menu.addItem(troubleshooting)
        menu.addItem(.separator())
        menu.addItem(link("Report an Issue\u{2026}", AppLinks.newIssue))
        menu.addItem(link("Whisper Studio on GitHub", AppLinks.repository))
        return menu
    }

    // MARK: Item factories

    private func native(_ title: String, _ action: Selector, key: String = "") -> NSMenuItem {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
        item.target = self
        return item
    }

    private func page(
        _ title: String, _ action: String, arg: String = "", key: String = "",
        needsSession: Bool = false
    ) -> PageMenuItem {
        let item = PageMenuItem(title: title, action: #selector(sendToPage(_:)), keyEquivalent: key)
        item.target = self
        item.pageAction = action
        item.pageArg = arg
        item.needsSession = needsSession
        return item
    }

    private func toggle(_ noun: String, pane: String, key: String = "") -> PageMenuItem {
        let item = page("Show \(noun)", "toggle-\(pane)", key: key)
        item.pane = pane
        item.noun = noun
        return item
    }

    private func link(_ title: String, _ url: URL) -> NSMenuItem {
        let item = native(title, #selector(openLink(_:)))
        item.representedObject = url
        return item
    }

    // MARK: Validation

    func validateMenuItem(_ menuItem: NSMenuItem) -> Bool {
        guard let item = menuItem as? PageMenuItem else {
            switch menuItem.action {
            case #selector(checkForUpdates(_:)), #selector(reloadPage(_:)):
                return webView != nil
            case #selector(openInBrowser(_:)):
                return webView?.url != nil
            default:
                return true
            }
        }
        guard webView != nil, state.ready else { return false }
        if let pane = item.pane {
            let current = state.panes[pane] ?? PageMenuState.Pane()
            item.title = (current.shown ? "Hide " : "Show ") + item.noun
            return current.shown || current.available
        }
        if let key = item.choiceKey {
            item.state = state.choices[key] == item.pageArg ? .on : .off
        }
        if let rule = item.checkRule { item.state = rule(state) ? .on : .off }
        if let rule = item.titleRule { item.title = rule(state) }
        if item.alwaysDisabled { return false }
        if item.needsSession && !state.hasSession { return false }
        return item.enableRule?(state) ?? true
    }

    // MARK: Actions

    @objc func sendToPage(_ sender: Any?) {
        guard let item = sender as? PageMenuItem, let webView else { return }
        bringWindowForward()
        let js =
            "window.dispatchEvent(new CustomEvent(\(jsStringLiteral(Self.pageEvent)), "
            + "{ detail: { action: \(jsStringLiteral(item.pageAction)), "
            + "arg: \(jsStringLiteral(item.pageArg)) } }))"
        webView.evaluateJavaScript(js, completionHandler: nil)
    }

    @objc func showAbout(_ sender: Any?) {
        aboutWindow.show()
    }

    /// Asks the page to check GitHub for a newer release now, past the
    /// backend's cache (src/components/common/UpdateNotice.tsx listens for
    /// the event). The page shows the Update notice or a toast with the answer.
    @objc func checkForUpdates(_ sender: Any?) {
        bringWindowForward()
        webView?.evaluateJavaScript(
            "window.dispatchEvent(new Event('ws-check-for-updates'))", completionHandler: nil)
    }

    @objc func reloadPage(_ sender: Any?) {
        webView?.reload()
    }

    @objc func openInBrowser(_ sender: Any?) {
        guard let url = webView?.url else { return }
        NSWorkspace.shared.open(url)
    }

    @objc func showLogs(_ sender: Any?) {
        revealLogs()
    }

    @objc func openLink(_ sender: Any?) {
        guard let url = (sender as? NSMenuItem)?.representedObject as? URL else { return }
        NSWorkspace.shared.open(url)
    }

    /// A page action answers in the main window, so show it first (the About
    /// window or another app may be in front).
    private func bringWindowForward() {
        NSApp.activate(ignoringOtherApps: true)
        webView?.window?.makeKeyAndOrderFront(nil)
    }
}
