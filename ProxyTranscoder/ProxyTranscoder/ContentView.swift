import SwiftUI

struct ContentView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        AppShell {
            Group {
                switch appState.step {
                case .idle, .ready:
                    MainUtilityView()
                case .scanning:
                    ScanningView()
                case .reorganizing:
                    ReorganizeProgressView()
                case .reorganizeComplete:
                    ReorganizeCompleteView()
                case .rendering:
                    RenderProgressView()
                case .renderComplete:
                    ResultsSummaryView()
                case .error:
                    ErrorView()
                }
            }
        }
        .sheet(isPresented: Bindable(appState).showProfilesEditor) {
            OutputProfilesEditor()
                .environment(appState)
        }
        .sheet(isPresented: Bindable(appState).showReorganize) {
            ReorganizeView()
                .environment(appState)
        }
        .alert(
            "Proxy Transcoder",
            isPresented: Binding(
                get: { appState.errorBanner != nil },
                set: { if !$0 { appState.errorBanner = nil } }
            )
        ) {
            Button("OK", role: .cancel) { appState.errorBanner = nil }
        } message: {
            Text(appState.errorBanner ?? "")
        }
    }
}
