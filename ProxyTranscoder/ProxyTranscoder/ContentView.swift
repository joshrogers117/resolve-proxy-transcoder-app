import SwiftUI

struct ContentView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        AppShell {
            Group {
                switch appState.step {
                case .folderSelection:
                    FolderPickerView()
                case .scanning:
                    StatusView(icon: "magnifyingglass", message: "Scanning for camera cards...")
                case .scanResults:
                    ScanResultsView()
                case .reorganizing:
                    ReorganizeProgressView()
                case .reorganizeComplete:
                    ReorganizeCompleteView()
                case .preflighting:
                    StatusView(icon: "checklist", message: "Running preflight checks...")
                case .preflightResults:
                    PreflightView()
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
    }
}
