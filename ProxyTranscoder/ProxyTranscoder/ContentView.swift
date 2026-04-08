import SwiftUI

struct ContentView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(spacing: 0) {
            // Toolbar with Resolve status
            HStack {
                Spacer()
                ResolveStatusBadge()
            }
            .padding(.horizontal)
            .padding(.vertical, 8)

            Divider()

            // Main content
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
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }
}

struct ResolveStatusBadge: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(appState.resolveConnected ? .green : .red)
                .frame(width: 8, height: 8)

            if appState.resolveConnected {
                Text("Resolve \(appState.resolveVersion ?? "")")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else {
                Text("Resolve not connected")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }
}

struct StatusView: View {
    let icon: String
    let message: String

    var body: some View {
        VStack(spacing: 16) {
            ProgressView()
                .scaleEffect(1.5)
            Label(message, systemImage: icon)
                .font(.headline)
                .foregroundStyle(.secondary)
        }
    }
}

struct ErrorView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(spacing: 20) {
            Image(systemName: "exclamationmark.triangle")
                .font(.system(size: 48))
                .foregroundStyle(.yellow)

            Text("Something went wrong")
                .font(.title2)
                .fontWeight(.semibold)

            if let message = appState.errorMessage {
                Text(message)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: 400)
            }

            Button("Go Back") {
                appState.reset()
            }
            .buttonStyle(.borderedProminent)
        }
    }
}
