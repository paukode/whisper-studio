// Whisper Studio: what the page tells the menu bar about itself.
//
// src/hooks/useAppMenu.ts posts it (src/services/appMenuBridge.ts gives its
// shape, AppMenuState) each time something the menus show changes.
// AppMenu.swift reads it to title, check and dim its items.

import Foundation

struct PageMenuState: Equatable {
    struct Pane: Equatable {
        var shown = false
        var available = false
    }

    /// One entry of a choice list: a submenu with one checked item.
    struct Choice: Equatable {
        var value: String
        var label: String
        var disabled = false
    }

    struct Folder: Equatable {
        var name: String
        var path: String
    }

    struct Recording: Equatable {
        /// The session in view records: the menu offers Stop.
        var here = false
        /// Another session records: Start is dimmed, Go to Recording works.
        var elsewhere = false
    }

    struct Sources: Equatable {
        var mic = true
        var micToggleable = false
        var systemAudio = false
        /// The app whose audio is captured; empty for none.
        var app = ""
        /// A take runs: its sources stay as they are until it stops.
        var locked = false
    }

    /// False until the page reports once (the splash shows, the page loads).
    var ready = false
    var panes: [String: Pane] = [:]
    var hasSession = false
    var sessionArchived = false
    var folders: [Folder] = []
    var recording = Recording()
    var sources = Sources()
    var hasTranscript = false
    /// The checked value of each choice list: theme, model, translate,
    /// target, speakers.
    var choices: [String: String] = [:]
    /// The entries of each choice list the page sends (all but theme).
    var lists: [String: [Choice]] = [:]

    init() {}

    /// Read the message body the page posts. Unknown or missing fields keep
    /// their defaults, so a malformed message only dims items.
    init(message body: Any) {
        guard let dict = body as? [String: Any] else { return }
        ready = true
        for (key, value) in dict["panes"] as? [String: Any] ?? [:] {
            guard let pane = value as? [String: Any] else { continue }
            panes[key] = Pane(
                shown: pane["shown"] as? Bool ?? false,
                available: pane["available"] as? Bool ?? false)
        }
        hasSession = dict["hasSession"] as? Bool ?? false
        sessionArchived = dict["sessionArchived"] as? Bool ?? false
        folders = (dict["folders"] as? [[String: Any]] ?? []).compactMap { folder in
            guard let path = folder["path"] as? String, !path.isEmpty else { return nil }
            let name = folder["name"] as? String ?? ""
            return Folder(name: name.isEmpty ? path : name, path: path)
        }
        if let rec = dict["recording"] as? [String: Any] {
            recording = Recording(
                here: rec["here"] as? Bool ?? false,
                elsewhere: rec["elsewhere"] as? Bool ?? false)
        }
        if let src = dict["sources"] as? [String: Any] {
            sources = Sources(
                mic: src["mic"] as? Bool ?? true,
                micToggleable: src["micToggleable"] as? Bool ?? false,
                systemAudio: src["systemAudio"] as? Bool ?? false,
                app: src["app"] as? String ?? "",
                locked: src["locked"] as? Bool ?? false)
        }
        hasTranscript = dict["hasTranscript"] as? Bool ?? false
        for (key, value) in dict["choices"] as? [String: Any] ?? [:] {
            if let value = value as? String { choices[key] = value }
        }
        for (key, value) in dict["lists"] as? [String: Any] ?? [:] {
            lists[key] = (value as? [[String: Any]] ?? []).compactMap { entry in
                guard let value = entry["value"] as? String, let label = entry["label"] as? String
                else { return nil }
                return Choice(value: value, label: label, disabled: entry["disabled"] as? Bool ?? false)
            }
        }
    }
}
