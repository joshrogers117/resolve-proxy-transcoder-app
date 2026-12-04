import SwiftUI

/// The window chrome: a minimal native toolbar (Resolve status on the
/// leading edge, Open Folder + Profiles on the trailing edge). No wizard.
struct AppShell<Content: View>: View {
    @Environment(AppState.self) private var appState
    @ViewBuilder let content: () -> Content

    var body: some View {
        content()
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .toolbar {
                ToolbarItem(placement: .navigation) {
                    ResolveStatusPill()
                }
                if #available(macOS 26.0, *) {
                    ToolbarSpacer(.flexible)
                }
                ToolbarItemGroup(placement: .primaryAction) {
                    if appState.step == .ready {
                        Button {
                            appState.chooseFolderAndScan()
                        } label: {
                            Label("Open Folder…", systemImage: "folder")
                        }
                        .help("Open another shoot folder or card (⌘O)")
                    }
                    if appState.emotionStudiosMode {
                        SettingsLink {
                            Label("Settings…", systemImage: "gearshape")
                        }
                    } else {
                        Button {
                            appState.showProfilesEditor = true
                        } label: {
                            Label("Profiles…", systemImage: "slider.horizontal.3")
                        }
                        .help(appState.outputProfiles.isEmpty ? "Loading output profiles…" : "Output profiles (⌥⌘,)")
                        .disabled(!appState.canOpenProfilesEditor)
                    }
                }
            }
    }
}
