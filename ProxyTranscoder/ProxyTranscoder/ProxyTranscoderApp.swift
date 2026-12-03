import SwiftUI
import AppKit

@main
struct ProxyTranscoderApp: App {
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
                .disabled(appState.step == .rendering)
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
