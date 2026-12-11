import AppKit
import WebKit

/// The main window's title bar is part of the page: the bar is transparent,
/// the page runs up under it, and the sessions pane and the header paint
/// their own colors behind the window buttons. The page reserves the bar's
/// height as an empty strip (html.mac-shell, --titlebar-h), and this view
/// covers that strip so it still moves the window and zooms it on a double
/// click, as a native title bar does.
final class TitleBarDragStrip: NSView {
    override var mouseDownCanMoveWindow: Bool { true }

    override func mouseDown(with event: NSEvent) {
        guard let window = window else { return }
        if event.clickCount == 2 {
            // Follow the user's Dock setting for a title bar double click.
            let action = UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") ?? "Maximize"
            switch action {
            case "Minimize": window.performMiniaturize(nil)
            case "None": break
            default: window.performZoom(nil)
            }
            return
        }
        window.performDrag(with: event)
    }
}

enum TitleBar {
    /// Make `window`'s title bar transparent over `webView`. Returns the view
    /// to use as the window's content view.
    static func install(window: NSWindow, webView: WKWebView) -> NSView {
        window.styleMask.insert(.fullSizeContentView)
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden

        let height = window.frame.height - window.contentLayoutRect.height
        let barHeight = height > 0 ? height : 28

        // Page zoom scales CSS pixels, so the page divides the bar's height
        // in points by the zoom. The zoom is known before the page loads
        // (PageZoom reads it from the same default).
        let saved = CGFloat(UserDefaults.standard.double(forKey: PageZoom.defaultsKey))
        let zoom = saved > 0 ? PageZoom.nearestLevel(to: saved) : 1.0
        let marker = "window.__WHISPER_MAC_SHELL = { titlebar: \(Int(barHeight.rounded())), zoom: \(zoom) };"
        webView.configuration.userContentController.addUserScript(
            WKUserScript(source: marker, injectionTime: .atDocumentStart, forMainFrameOnly: true))

        let container = NSView(frame: webView.frame)
        webView.autoresizingMask = [.width, .height]
        container.addSubview(webView)

        let strip = TitleBarDragStrip(
            frame: NSRect(
                x: 0, y: container.bounds.height - barHeight,
                width: container.bounds.width, height: barHeight))
        strip.autoresizingMask = [.width, .minYMargin]
        container.addSubview(strip)

        let center = NotificationCenter.default
        center.addObserver(forName: PageZoom.didChange, object: nil, queue: .main) { note in
            guard let level = note.object as? CGFloat else { return }
            webView.evaluateJavaScript(
                "localStorage.setItem('whisper_mac_page_zoom', '\(level)'); "
                    + "window.__whisperApplyTitleBar && window.__whisperApplyTitleBar()")
        }

        // Full screen has no title bar: the page drops its strip and the
        // drag strip goes away until the window leaves full screen.
        center.addObserver(
            forName: NSWindow.willEnterFullScreenNotification, object: window, queue: .main
        ) { _ in
            strip.isHidden = true
            webView.evaluateJavaScript("document.documentElement.classList.add('mac-fullscreen')")
        }
        center.addObserver(
            forName: NSWindow.didExitFullScreenNotification, object: window, queue: .main
        ) { _ in
            strip.isHidden = false
            webView.evaluateJavaScript("document.documentElement.classList.remove('mac-fullscreen')")
        }
        return container
    }
}
