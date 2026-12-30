// A window of our own for the live desktop checks: one button, one text field, one password
// field. It writes a line to the file named by its first argument each time the button fires,
// so a test can tell a real press from a claimed one.

import AppKit

@MainActor
final class Delegate: NSObject, NSApplicationDelegate {
    private let log: String
    private var window: NSWindow?

    init(log: String) {
        self.log = log
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let frame = NSRect(x: 80, y: 80, width: 380, height: 220)
        let window = NSWindow(
            contentRect: frame, styleMask: [.titled], backing: .buffered, defer: false)
        window.title = "SUAR fixture"
        let label = NSTextField(labelWithString: "SUAR fixture window")
        label.font = NSFont.systemFont(ofSize: 22)
        label.frame = NSRect(x: 20, y: 160, width: 340, height: 34)
        let button = NSButton(title: "Press me", target: self, action: #selector(pressed))
        button.frame = NSRect(x: 20, y: 110, width: 120, height: 32)
        let note = NSTextField(string: "before")
        note.setAccessibilityLabel("Note")
        note.frame = NSRect(x: 20, y: 70, width: 340, height: 24)
        let secret = NSSecureTextField(string: "do-not-read-me")
        secret.setAccessibilityLabel("Passphrase")
        secret.frame = NSRect(x: 20, y: 30, width: 340, height: 24)
        for view in [label, button, note, secret] {
            window.contentView?.addSubview(view)
        }
        window.orderFrontRegardless()
        self.window = window
    }

    @objc func pressed() {
        guard let stream = fopen(log, "a") else { return }
        fputs("pressed\n", stream)
        fclose(stream)
    }
}

let delegate = Delegate(log: CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "/dev/null")
let application = NSApplication.shared
application.setActivationPolicy(.regular)
application.delegate = delegate
application.run()
