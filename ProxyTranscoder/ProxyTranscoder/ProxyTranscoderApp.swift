import SwiftUI
import AppKit

/// Quit handling: confirm before stopping a render / reorganize, and always
/// stop the Python bridge cleanly (SIGTERM → it finishes the current folder
/// move and flushes the reorganize log) on the way out.
final class AppDelegate: NSObject, NSApplicationDelegate {
    weak var appState: AppState?

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let appState, appState.step == .rendering || appState.step == .reorganizing else {
            return .terminateNow
        }
        let isRender = appState.step == .rendering
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = isRender ? "A render is in progress" : "A reorganization is in progress"
        alert.informativeText = isRender
            ? "Quitting now will stop the render and may leave unfinished proxy files. Unfinished proxies are replaced the next time you render."
            : "Quitting now will stop the reorganization after the folder currently being moved. You can undo or finish it later from the reorganize log."
        alert.addButton(withTitle: "Keep Running")   // default (Return)
        let stop = alert.addButton(withTitle: "Stop & Quit")
        stop.hasDestructiveAction = true
        guard alert.runModal() == .alertSecondButtonReturn else { return .terminateCancel }
        appState.requestStopForQuit()
        // Wait for the bridge off the main thread (no beachball), then let
        // AppKit finish quitting.
        let bridge = appState.bridge
        DispatchQueue.global(qos: .userInitiated).async {
            // Give the cancel a moment to reach the bridge before SIGTERM.
            usleep(300_000)
            bridge.stop(timeout: 8)
            Task { @MainActor in
                NSApp.reply(toApplicationShouldTerminate: true)
            }
        }
        return .terminateLater
    }

    func applicationWillTerminate(_ notification: Notification) {
        appState?.bridge.stop()
    }
}

@main
struct ProxyTranscoderApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @State private var appState: AppState

    init() {
        let snapshotDir = SnapshotRunner.requestedDirectory
        // Snapshot mode never starts the Python bridge or the Resolve monitor.
        _appState = State(initialValue: AppState(previewMode: snapshotDir != nil))
        if let snapshotDir {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                MainActor.assumeIsolated {
                    SnapshotRunner.renderAll(to: snapshotDir)
                    NSApp.terminate(nil)
                }
            }
        }
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environment(appState)
                .frame(minWidth: 520, idealWidth: 580, minHeight: 620, idealHeight: 740)
                .onAppear { appDelegate.appState = appState }
        }
        .defaultSize(width: 580, height: 740)
        .windowResizability(.contentMinSize)
        .windowStyle(.titleBar)
        .windowToolbarStyle(.unified(showsTitle: false))
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("Open Folder…") {
                    appState.chooseFolderAndScan()
                }
                .keyboardShortcut("o", modifiers: .command)
                .disabled(!appState.canChangeFolder)
            }
            CommandGroup(after: .appSettings) {
                Button("Output Profiles…") {
                    appState.showProfilesEditor = true
                }
                .keyboardShortcut(",", modifiers: .command)
                .disabled(!appState.canOpenProfilesEditor)
            }
            CommandGroup(after: .help) {
                Divider()
                Button("Open Bridge Log…") {
                    Task { await appState.openBridgeLog() }
                }
            }
        }
    }
}
