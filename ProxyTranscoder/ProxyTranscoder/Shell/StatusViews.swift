import SwiftUI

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
        VStack(spacing: Spacing.lg) {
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
        VStack(spacing: Spacing.xl) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 48))
                .foregroundStyle(.red)
                .symbolRenderingMode(.hierarchical)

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
