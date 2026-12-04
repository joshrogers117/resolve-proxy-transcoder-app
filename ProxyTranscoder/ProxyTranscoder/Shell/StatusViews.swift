import SwiftUI

/// Compact Resolve connection indicator for the toolbar. While Resolve isn't
/// running it's a button that launches it.
struct ResolveStatusPill: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        if appState.resolveConnected {
            pill
                .help("Connected to DaVinci Resolve Studio")
        } else {
            Button { appState.launchResolve() } label: { pill }
                .buttonStyle(.plain)
                .help("DaVinci Resolve Studio isn't running. Click to launch DaVinci Resolve.")
        }
    }

    private var pill: some View {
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
        .contentShape(Capsule())
        .fixedSize()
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
            Text("Scanning \(appState.scanningFolderName ?? appState.selectedFolder?.lastPathComponent ?? "folder")…")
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
    @State private var isDragOver = false

    /// The previous folder is still loaded (a rescan / new scan failed).
    private var canGoBack: Bool { !appState.cards.isEmpty && appState.selectedFolder != nil }

    var body: some View {
        VStack(spacing: Spacing.lg) {
            Image(systemName: appState.errorIsEmptyFolder ? "folder.badge.questionmark" : "exclamationmark.triangle.fill")
                .font(.system(size: 40))
                .foregroundStyle(appState.errorIsEmptyFolder ? Color.secondary : Color.orange)
                .symbolRenderingMode(.hierarchical)

            Text(appState.errorIsEmptyFolder ? "No Camera Cards Found" : "Something went wrong")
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
                if canGoBack {
                    Button("Back to \(appState.selectedFolder?.lastPathComponent ?? "Folder")") {
                        Task { await appState.returnToReady() }
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    .keyboardShortcut(.defaultAction)
                }
                Button("Choose Another Folder…") {
                    // The open panel comes first; nothing is reset unless a
                    // folder is actually picked (scan replaces the state then).
                    appState.chooseFolderAndScan()
                }
                .controlSize(.large)
                if canGoBack {
                    Button("Start Over") { appState.reset() }
                        .controlSize(.large)
                } else {
                    Button("Start Over") { appState.reset() }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.large)
                        .keyboardShortcut(.defaultAction)
                }
            }

            if !appState.errorIsEmptyFolder {
                Button("Open Bridge Log") {
                    Task { await appState.openBridgeLog() }
                }
                .buttonStyle(.link)
                .font(.callout)
                .help("Reveal the Python bridge's log in Finder")
            }
        }
        .padding(Spacing.xl)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .acceptsFolderDrop(isTargeted: $isDragOver)
        .overlay {
            if isDragOver { FolderDropHighlight() }
        }
    }
}

/// Dashed accent outline shown while a folder is dragged over a view that
/// scans what's dropped on it.
struct FolderDropHighlight: View {
    var title: String = "Drop to scan this folder"

    var body: some View {
        RoundedRectangle(cornerRadius: Radius.lg, style: .continuous)
            .strokeBorder(Color.accentColor, style: StrokeStyle(lineWidth: 2, dash: [7, 5]))
            .background(Color.accentColor.opacity(0.06))
            .overlay(Label(title, systemImage: "arrow.down.circle.fill")
                .font(.headline)
                .padding(Spacing.md)
                .background(.regularMaterial, in: Capsule()))
            .padding(Spacing.sm)
            .allowsHitTesting(false)
    }
}
