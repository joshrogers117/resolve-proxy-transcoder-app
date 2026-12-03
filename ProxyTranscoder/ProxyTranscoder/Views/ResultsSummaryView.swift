import SwiftUI
import AppKit

struct ResultsSummaryView: View {
    @Environment(AppState.self) private var appState

    private var results: [RenderResultItem] {
        appState.renderResult?.results ?? []
    }

    private var successCount: Int { results.filter(\.success).count }
    private var failCount: Int { results.filter { !$0.success }.count }

    private var skippedCards: [SkippedCardInfo] {
        appState.preflightResult?.skippedCards ?? []
    }

    private var firstOutput: String? {
        results.first(where: { $0.success })?.outputDir
    }

    var body: some View {
        ScrollView {
            VStack(spacing: Spacing.lg) {
                StatusBanner(
                    failCount: failCount,
                    totalRendered: appState.renderResult?.totalRendered ?? 0,
                    skippedCount: skippedCards.count,
                    profileName: appState.renderResult?.profileName,
                    profileSummary: appState.renderResult?.profileSummary,
                    alreadyDone: appState.renderResult?.clipsAlreadyDone ?? 0
                )

                if !results.isEmpty {
                    RenderedCard(results: results)
                }

                if !skippedCards.isEmpty {
                    SkippedCard(cards: skippedCards)
                }
            }
            .padding(Spacing.lg)
        }
        .scrollBounceBehavior(.basedOnSize)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            actionBar
        }
    }

    private var totalFailed: Int {
        appState.renderResult?.totalFailed ?? 0
    }

    private var actionBar: some View {
        HStack(spacing: Spacing.sm) {
            if let firstOutput {
                Button {
                    NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: firstOutput)
                } label: {
                    Label("Reveal in Finder", systemImage: "folder")
                }
                .controlSize(.large)
            }

            if totalFailed > 0 || failCount > 0 {
                Button {
                    Task { await appState.retryFailed() }
                } label: {
                    Label("Retry Failed", systemImage: "arrow.clockwise")
                }
                .controlSize(.large)
                .disabled(!appState.resolveConnected)
                .help("Render again: only clips without a verified proxy are redone")
            }

            Spacer()

            Button {
                Task { await appState.returnToReady() }
            } label: {
                Text("Done")
                    .frame(minWidth: 80)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .keyboardShortcut(.defaultAction)
            .help("Back to \(appState.selectedFolder?.lastPathComponent ?? "the folder")")
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(.bar)
        .overlay(Divider(), alignment: .top)
    }
}

// MARK: - Status Banner

private struct StatusBanner: View {
    let failCount: Int
    let totalRendered: Int
    let skippedCount: Int
    var profileName: String? = nil
    var profileSummary: String? = nil
    var alreadyDone: Int = 0

    private var symbol: String {
        failCount == 0 ? "checkmark.seal.fill" : "exclamationmark.triangle.fill"
    }

    private var color: Color {
        failCount == 0 ? .green : .orange
    }

    private var title: String {
        failCount == 0 ? "Render Complete" : "Render Completed with Errors"
    }

    private var subtitle: String {
        var parts: [String] = ["\(totalRendered) clip\(totalRendered == 1 ? "" : "s") rendered"]
        if failCount > 0 { parts.append("\(failCount) failed") }
        if alreadyDone > 0 { parts.append("\(alreadyDone) already had proxies") }
        if skippedCount > 0 { parts.append("\(skippedCount) card\(skippedCount == 1 ? "" : "s") skipped") }
        return parts.joined(separator: " · ")
    }

    var body: some View {
        HStack(spacing: Spacing.md) {
            Image(systemName: symbol)
                .font(.system(size: 30))
                .foregroundStyle(color)
                .symbolRenderingMode(.hierarchical)

            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.title3)
                    .fontWeight(.semibold)
                Text(subtitle)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                if let profileName {
                    Text("Rendered with \(profileName)" + (profileSummary.map { ": \($0)" } ?? ""))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
            }

            Spacer()
        }
        .cardStyle()
    }
}

// MARK: - Rendered card

private struct RenderedCard: View {
    let results: [RenderResultItem]

    var body: some View {
        SectionCard(
            title: "Rendered",
            symbol: "checkmark.circle",
            trailing: "\(results.count)"
        ) {
            VStack(spacing: 0) {
                ForEach(Array(results.enumerated()), id: \.element.id) { index, result in
                    ResultRow(result: result)
                        .padding(.vertical, Spacing.sm)
                    if index < results.count - 1 {
                        Divider()
                    }
                }
            }
        }
    }
}

private struct ResultRow: View {
    let result: RenderResultItem

    var body: some View {
        HStack(alignment: .top, spacing: Spacing.sm) {
            Image(systemName: result.success ? "checkmark.circle.fill" : "xmark.circle.fill")
                .foregroundStyle(result.success ? .green : .red)
                .padding(.top, 2)

            VStack(alignment: .leading, spacing: 2) {
                Text(result.timelineName)
                    .font(.body)
                    .fontWeight(.medium)
                Text(result.cameraLabel)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                if let error = result.error {
                    Text(error)
                        .font(.caption)
                        .foregroundStyle(.red)
                        .lineLimit(2)
                }
                if let failed = result.failedClips, !failed.isEmpty {
                    FailedClipsList(lines: failed)
                }
                ForEach(result.warnings ?? [], id: \.self) { warning in
                    Label(warning, systemImage: "exclamationmark.triangle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .lineLimit(2)
                }
            }

            Spacer()

            VStack(alignment: .trailing, spacing: Spacing.xs) {
                Chip(
                    text: "\(result.outputClipCount)/\(result.sourceClipCount) clips",
                    tone: result.success ? .success : .warning,
                    monospacedDigits: true
                )
                if let outputDir = result.outputDir {
                    Button {
                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: outputDir)
                    } label: {
                        HStack(spacing: 3) {
                            Image(systemName: "folder")
                            Text(URL(fileURLWithPath: outputDir).lastPathComponent)
                                .lineLimit(1)
                                .truncationMode(.middle)
                        }
                        .font(.caption)
                    }
                    .buttonStyle(.plain)
                    .foregroundStyle(.secondary)
                    .help("Reveal in Finder")
                }
            }
        }
    }
}

/// Clips whose proxy is missing or failed verification. Rendering again
/// retries exactly these; the rest are kept.
private struct FailedClipsList: View {
    let lines: [String]
    @State private var expanded = false

    private var shown: [String] { expanded ? lines : Array(lines.prefix(3)) }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("\(lines.count) clip\(lines.count == 1 ? "" : "s") failed verification — render again to retry \(lines.count == 1 ? "it" : "them")")
                .font(.caption)
                .fontWeight(.medium)
                .foregroundStyle(.red)
            ForEach(shown, id: \.self) { line in
                Text(line)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .textSelection(.enabled)
            }
            if lines.count > 3 {
                Button(expanded ? "Show fewer" : "Show all \(lines.count)") { expanded.toggle() }
                    .buttonStyle(.link)
                    .font(.caption)
            }
        }
    }
}

// MARK: - Skipped card

private struct SkippedCard: View {
    let cards: [SkippedCardInfo]

    var body: some View {
        SectionCard(
            title: "Skipped — Already Proxied",
            symbol: "arrow.right.circle",
            tone: .orange,
            trailing: "\(cards.count)"
        ) {
            VStack(spacing: 0) {
                ForEach(Array(cards.enumerated()), id: \.element.id) { index, card in
                    HStack(spacing: Spacing.sm) {
                        Image(systemName: "checkmark.circle.fill")
                            .foregroundStyle(.green)
                        VStack(alignment: .leading, spacing: 2) {
                            Text("\(card.cameraLabel) · \(card.cardId)")
                                .font(.body)
                                .fontWeight(.medium)
                            Text(card.reason)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Chip(text: "\(card.clipCount) clips", tone: .neutral, monospacedDigits: true)
                    }
                    .padding(.vertical, Spacing.sm)
                    if index < cards.count - 1 {
                        Divider()
                    }
                }
            }
        }
    }
}
