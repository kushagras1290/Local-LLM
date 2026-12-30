import AppKit
import Carbon.HIToolbox
import SwiftUI
import UserNotifications

@main
@MainActor
enum Main {
    // Synchronous on purpose: running the app inside an async main would stall every main-actor task.
    static func main() {
        if CommandLine.arguments.contains("--self-test") {
            Task { await SelfTest.run() }
            RunLoop.main.run()
        }
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.regular)
        withExtendedLifetime(delegate) { app.run() }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, UNUserNotificationCenterDelegate {
    private let store = Store()
    /// A window of our own, not a popover on the menu bar icon: macOS may hide that icon.
    private let panel = NSWindow(contentRect: .zero, styleMask: [.titled, .closable, .miniaturizable, .resizable],
                                 backing: .buffered, defer: false)
    private var presented: Set<String> = []
    private var item: NSStatusItem!
    private var hotKey: EventHotKeyRef?

    func applicationDidFinishLaunching(_: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.target = self
        item.button?.action = #selector(toggle)
        panel.title = "SUAR"
        panel.isReleasedWhenClosed = false
        panel.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        panel.contentViewController = NSHostingController(rootView: RootView(store: store))
        panel.setContentSize(NSSize(width: 960, height: 680))
        panel.contentMinSize = NSSize(width: 640, height: 520)
        panel.delegate = self
        UNUserNotificationCenter.current().delegate = self
        NSApp.mainMenu = Self.editMenu()
        registerHotKey()
        allowNewLines()
        watch()
        Task { await store.run() }
        // Opened by hand it shows its window; started at login it stays out of the way.
        if !Self.startedAtLogin { show() }
    }

    private static var startedAtLogin: Bool {
        let event = NSAppleEventManager.shared().currentAppleEvent
        return event?.paramDescriptor(forKeyword: keyAEPropData)?.enumCodeValue == keyAELaunchedAsLogInItem
    }

    @objc private func toggle() {
        if panel.isVisible && panel.isKeyWindow { panel.close(); return }
        show()
    }

    private func show() {
        place()
        NSApp.activate()
        panel.deminiaturize(nil)
        panel.makeKeyAndOrderFront(nil)
        store.refresh()
    }

    /// Centres the window when it is opening; one already open stays where the owner put it.
    private func place() {
        guard !panel.isVisible && !panel.isMiniaturized else { return }
        panel.layoutIfNeeded()
        panel.center()
    }

    /// The green button fills the screen; pressing it again restores the earlier size.
    func windowWillUseStandardFrame(_: NSWindow, defaultFrame: NSRect) -> NSRect { defaultFrame }

    /// Opening the app again (Finder, Spotlight, `open`) shows the window.
    func applicationShouldHandleReopen(_: NSApplication, hasVisibleWindows _: Bool) -> Bool {
        show()
        return false
    }

    /// Puts a new approval in front of the owner. It does not take the keyboard, so typing that
    /// was meant for another app cannot answer it.
    private func present() {
        let waiting = Set(store.approvals.map(\.id))
        let fresh = store.approvals.first { !presented.contains($0.id) }
        presented = waiting
        guard let fresh, !panel.isVisible else { return }
        store.openChat(fresh.taskID)
        place()
        panel.orderFrontRegardless()
    }

    private func watch() {
        withObservationTracking {
            present()
            let (symbol, label) = store.listening ? ("mic.circle.fill", "SUAR, voice session on")
                : store.attention ? ("hand.raised.circle.fill", "SUAR, waiting for you")
                : store.working ? ("circle.dotted.circle", "SUAR, working")
                : store.link == .online ? ("circle.circle", "SUAR, ready") : ("circle.slash", "SUAR, off")
            item.button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: label)
        } onChange: { [weak self] in
            Task { @MainActor in self?.watch() }
        }
    }

    /// Return sends; Control-Return or Shift-Return starts a new line at the cursor.
    private func allowNewLines() {
        NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            let breaks = !event.modifierFlags.intersection([.control, .shift]).isEmpty
            let isReturn = event.keyCode == UInt16(kVK_Return) || event.keyCode == UInt16(kVK_ANSI_KeypadEnter)
            guard breaks, isReturn, let editor = event.window?.firstResponder as? NSTextView else { return event }
            editor.insertNewlineIgnoringFieldEditor(nil)
            return nil
        }
    }

    /// Control-Option-Space. Carbon hot keys need no Accessibility permission.
    private func registerHotKey() {
        var kind = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, _, context in
            let delegate = Unmanaged<AppDelegate>.fromOpaque(context!).takeUnretainedValue()
            MainActor.assumeIsolated { delegate.toggle() }
            return noErr
        }, 1, &kind, Unmanaged.passUnretained(self).toOpaque(), nil)
        let id = EventHotKeyID(signature: OSType(0x53554152), id: 1)
        RegisterEventHotKey(UInt32(kVK_Space), UInt32(controlKey | optionKey), id, GetApplicationEventTarget(), 0, &hotKey)
    }

    /// A menu bar app has no visible menu, but text fields need these shortcuts.
    private static func editMenu() -> NSMenu {
        let edit = NSMenu(title: "Edit")
        for (title, action, key) in [("Undo", "undo:", "z"), ("Cut", "cut:", "x"), ("Copy", "copy:", "c"),
                                     ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")] {
            edit.addItem(withTitle: title, action: Selector(action), keyEquivalent: key)
        }
        edit.addItem(withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        let holder = NSMenuItem()
        holder.submenu = edit
        let application = NSMenu()
        application.addItem(withTitle: "Quit SUAR", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let first = NSMenuItem()
        first.submenu = application
        let main = NSMenu()
        main.addItem(first)
        main.addItem(holder)
        return main
    }

    nonisolated func userNotificationCenter(_: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        let task = response.notification.request.content.userInfo["task"] as? String
        await MainActor.run {
            if let task { store.openChat(task) }
            show()
        }
    }
}
