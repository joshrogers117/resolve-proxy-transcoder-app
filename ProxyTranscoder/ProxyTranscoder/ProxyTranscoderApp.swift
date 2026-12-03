import SwiftUI

@main
struct ProxyTranscoderApp: App {
    @State private var appState = AppState()

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environment(appState)
                .frame(minWidth: 900, minHeight: 640)
        }
        .windowStyle(.titleBar)
        .windowToolbarStyle(.unified(showsTitle: false))
        .commands {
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
