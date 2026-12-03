import SwiftUI

/// Compact Resolve connection indicator for the toolbar.
struct ResolveStatusPill: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(appState.resolveConnected ? Color.green : Color.orange)
                .frame(width: 7, height: 7)
                .shadow(color: (appState.resolveConnected ? Color.green : Color.orange).opacity(0.6), radius: 2)
            Text(label)
                .font(.callout)
                .foregroundStyle(appState.resolveConnected ? .primary : .secondary)
                .lineLimit(1)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 4)
        .background(.quaternary.opacity(0.6), in: Capsule())
        .fixedSize()
        .help(appState.resolveConnected
              ? "Connected to DaVinci Resolve Studio"
              : "DaVinci Resolve Studio isn't running. Open it to read clips and render.")
    }

    private var label: String {
        guard appState.resolveConnected else { return "Open Resolve" }
        if let version = appState.resolveVersion, !version.isEmpty {
            return "Resolve \(shortVersion(version))"
        }
        return "Resolve"
    }

    /// "21.2.0.0012" → "21.2"
    private func shortVersion(_ version: String) -> String {
        let parts = version.split(whereSeparator: { !$0.isNumber })
        guard parts.count >= 2 else { return version }
        return "\(parts[0]).\(parts[1])"
    }
}

/// Inline loading state while a folder is scanned.
struct ScanningView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(spacing: Spacing.md) {
            ProgressView()
                .controlSize(.large)
            Text("Scanning \(appState.selectedFolder?.lastPathComponent ?? "folder")…")
                .font(.headline)
            Text("Looking for camera cards, clips and existing proxies.")
                .font(.callout)
                .foregroundStyle(.secondary)
        }
        .padding(Spacing.xl)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct ErrorView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(spacing: Spacing.lg) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 40))
                .foregroundStyle(.orange)
                .symbolRenderingMode(.hierarchical)

            Text("Something went wrong")
                .font(.title3)
                .fontWeight(.semibold)

            if let message = appState.errorMessage {
                Text(message)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .textSelection(.enabled)
                    .frame(maxWidth: 400)
            }

            HStack(spacing: Spacing.sm) {
                if !appState.cards.isEmpty {
                    Button("Back to Folder") {
                        Task { await appState.returnToReady() }
                    }
                    .controlSize(.large)
                }
                Button("Choose Another Folder…") {
                    appState.reset()
                    appState.chooseFolderAndScan()
                }
                .controlSize(.large)
                Button("Start Over") {
                    appState.reset()
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(Spacing.xl)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}
