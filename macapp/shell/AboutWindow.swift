// Whisper Studio: the About window (Whisper Studio > About Whisper Studio).
//
// The app icon, the name, "Version <version> (<commit>)", the date of that
// commit, and two buttons: Documentation and Release Notes. It replaces the
// standard AppKit About panel. build_app.sh writes the version, the commit
// and its date into Info.plist (CFBundleShortVersionString, WSCommit,
// WSCommitDate).

import AppKit

/// The text the About window shows, read from Info.plist.
struct AboutInfo {
    let version: String
    let commit: String
    let date: String

    init(info: [String: Any]?, locale: Locale = .current) {
        version = Self.displayVersion(info?["CFBundleShortVersionString"] as? String ?? "")
        commit = info?["WSCommit"] as? String ?? ""
        date = Self.displayDate(info?["WSCommitDate"] as? String ?? "", locale: locale)
    }

    /// "Version 2.18.0 (703100df)". The commit part goes when it is unknown.
    var versionLine: String {
        let base = "Version \(version.isEmpty ? "unknown" : version)"
        return commit.isEmpty ? base : "\(base) (\(commit))"
    }

    /// git describe gives "2.18.0-32-g656f5025" past a tag. The hash is shown
    /// on its own, so keep "2.18.0-32" (the commit count tells a build from
    /// the release).
    static func displayVersion(_ raw: String) -> String {
        guard let range = raw.range(of: #"-g[0-9a-f]{4,}$"#, options: .regularExpression) else {
            return raw
        }
        return String(raw[..<range.lowerBound])
    }

    /// "2026-12-10" to "Dec 10, 2026" in the user's locale. Empty when unset
    /// or unreadable.
    static func displayDate(_ iso: String, locale: Locale) -> String {
        let parser = DateFormatter()
        parser.locale = Locale(identifier: "en_US_POSIX")
        parser.timeZone = TimeZone(identifier: "UTC")
        parser.dateFormat = "yyyy-MM-dd"
        guard let date = parser.date(from: iso) else { return "" }
        let out = DateFormatter()
        out.locale = locale
        out.timeZone = TimeZone(identifier: "UTC")
        out.dateStyle = .medium
        out.timeStyle = .none
        return out.string(from: date)
    }
}

final class AboutWindowController: NSObject {

    private var window: NSWindow?

    func show() {
        let window = self.window ?? makeWindow()
        self.window = window
        if !window.isVisible { window.center() }
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    private func makeWindow() -> NSWindow {
        let about = AboutInfo(info: Bundle.main.infoDictionary)

        let icon = NSImageView(image: NSApp.applicationIconImage)
        icon.imageScaling = .scaleProportionallyUpOrDown
        icon.translatesAutoresizingMaskIntoConstraints = false
        icon.widthAnchor.constraint(equalToConstant: 112).isActive = true
        icon.heightAnchor.constraint(equalToConstant: 112).isActive = true

        let name = label("Whisper Studio", NSFont.systemFont(ofSize: 24, weight: .medium))
        let version = label(about.versionLine, NSFont.systemFont(ofSize: 13))
        version.isSelectable = true
        let date = label(about.date, NSFont.systemFont(ofSize: 13))
        date.textColor = .secondaryLabelColor
        date.isHidden = about.date.isEmpty

        let docs = button("Documentation", url: AppLinks.documentation)
        let notes = button("Release Notes", url: AppLinks.latestRelease)

        let stack = NSStackView(views: [icon, name, version, date, docs, notes])
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 6
        stack.setCustomSpacing(14, after: icon)
        stack.setCustomSpacing(10, after: name)
        stack.setCustomSpacing(26, after: date)
        stack.setCustomSpacing(10, after: docs)
        stack.edgeInsets = NSEdgeInsets(top: 40, left: 28, bottom: 28, right: 28)
        for view in [docs, notes] {
            view.widthAnchor.constraint(equalTo: stack.widthAnchor, constant: -56).isActive = true
        }

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 300, height: 380),
            styleMask: [.titled, .closable, .fullSizeContentView],
            backing: .buffered,
            defer: false)
        window.isReleasedWhenClosed = false
        window.title = "About Whisper Studio"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isMovableByWindowBackground = true
        window.contentView = stack
        return window
    }

    private func label(_ text: String, _ font: NSFont) -> NSTextField {
        let field = NSTextField(labelWithString: text)
        field.font = font
        field.alignment = .center
        return field
    }

    private func button(_ title: String, url: URL) -> NSButton {
        let button = NSButton(title: title, target: self, action: #selector(openLink(_:)))
        button.bezelStyle = .rounded
        button.controlSize = .large
        button.identifier = NSUserInterfaceItemIdentifier(url.absoluteString)
        return button
    }

    @objc private func openLink(_ sender: NSButton) {
        guard let raw = sender.identifier?.rawValue, let url = URL(string: raw) else { return }
        NSWorkspace.shared.open(url)
    }
}
