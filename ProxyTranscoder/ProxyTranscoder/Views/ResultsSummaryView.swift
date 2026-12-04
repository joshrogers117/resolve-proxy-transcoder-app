import SwiftUI
import AppKit

struct ResultsSummaryView: View {
    @Environment(AppState.self) private var appState
    @State private var isDragOver = false

    private var result: RenderResult? { appState.renderResult }

    private var results: [RenderResultItem] {
        result?.results ?? []
    }

    /// Jobs that failed outright or verified fewer clips than they rendered.
    private var failCount: Int { results.filter { !$0.isFullyVerified }.count }

    private var cancelled: Bool { appState.renderWasCancelled }

    private var skippedCards: [SkippedCardInfo] {
        appState.preflightResult?.skippedCards ?? []
    }

    private var totalRendered: Int { result?.totalRendered ?? 0 }
    private var totalFailed: Int { result?.totalFailed ?? 0 }

    /// Clips this run meant to render but didn't (cancel stopped them, or
    /// they never reached a job): at least the bridge's failed count.
    private var notRendered: Int {
        let planned = appState.preflightResult?.clipsToRender ?? 0
        return max(totalFailed, planned - totalRendered)
    }

    /// Every distinct folder this run wrote proxies into.
    private var outputFolders: [String] {
        var seen = Set<String>()
        return results.filter { $0.outputClipCount > 0 }.compactMap(\.outputDir)
            .filter { seen.insert($0).inserted }
    }

    var body: some View {
        ScrollView {
            VStack(spacing: Spacing.lg) {
                if cancelled {
                    CancelledBanner(finished: totalRendered, notRendered: notRendered,
                                    profileName: result?.profileName,
                                    profileSummary: result?.profileSummary)
                } else {
                    StatusBanner(
                        failedJobs: failCount,
                        failedClips: totalFailed,
                        totalRendered: totalRendered,
                        skippedCount: skippedCards.count,
                        skippedClips: skippedCards.reduce(0) { $0 + $1.clipCount },
                        profileName: result?.profileName,
                        profileSummary: result?.profileSummary,
                        alreadyDone: result?.clipsAlreadyDone ?? 0
                    )
                }

                if !results.isEmpty {
                    RenderedCard(results: results, cancelled: cancelled)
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
        .acceptsFolderDrop(isTargeted: $isDragOver)
        .overlay {
            if isDragOver { FolderDropHighlight(title: "Drop to scan another folder") }
        }
    }

    private var actionBar: some View {
        HStack(spacing: Spacing.sm) {
            if !outputFolders.isEmpty {
                Button {
                    revealOutputFolders()
                } label: {
                    Label("Reveal in Finder", systemImage: "folder")
                }
                .controlSize(.large)
                .help(outputFolders.count == 1
                      ? Format.path(outputFolders[0])
                      : "Select all \(outputFolders.count) proxy folders in Finder")
            }

            if cancelled {
                if notRendered > 0 {
                    Button {
                        Task { await appState.retryFailed() }
                    } label: {
                        Label("Resume Remaining", systemImage: "play.fill")
                    }
                    .controlSize(.large)
                    .disabled(!appState.resolveConnected)
                    .help(appState.resolveConnected
                          ? "Render the \(Format.plural(notRendered, "clip")) that didn't finish; finished proxies are kept"
                          : "Open DaVinci Resolve to resume")
                }
            } else if totalFailed > 0 || failCount > 0 {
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

    /// Finder selects every proxy folder at once (one window per parent).
    private func revealOutputFolders() {
        let fm = FileManager.default
        let urls = outputFolders.filter { fm.fileExists(atPath: $0) }.map { URL(fileURLWithPath: $0) }
        if urls.isEmpty, let first = outputFolders.first {
            NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: first)
        } else {
            NSWorkspace.shared.activateFileViewerSelecting(urls)
        }
    }
}

extension RenderResultItem {
    /// Every source clip of the job has a verified proxy.
    var isFullyVerified: Bool { success && outputClipCount >= sourceClipCount }
}

// MARK: - Status Banner

private struct StatusBanner: View {
    let failedJobs: Int
    let failedClips: Int
    let totalRendered: Int
    let skippedCount: Int
    let skippedClips: Int
    var profileName: String? = nil
    var profileSummary: String? = nil
    var alreadyDone: Int = 0

    private var hasFailures: Bool { failedClips > 0 || failedJobs > 0 }

    private var symbol: String {
        hasFailures ? "exclamationmark.triangle.fill" : "checkmark.seal.fill"
    }

    private var color: Color {
        hasFailures ? .orange : .green
    }

    private var title: String {
        guard hasFailures else { return "Render Complete" }
        return totalRendered > 0 ? "Render Completed with Errors" : "Render Failed"
    }

    private var subtitle: String {
        var parts: [String] = ["\(Format.plural(totalRendered, "clip")) rendered"]
        if failedClips > 0 {
            parts.append("\(Format.plural(failedClips, "clip")) failed")
        } else if failedJobs > 0 {
            parts.append("\(Format.plural(failedJobs, "timeline")) failed")
        }
        // clips_already_done counts every selected clip that already had a
        // proxy, including the cards skipped outright; don't count those twice.
        let resumed = max(0, alreadyDone - skippedClips)
        if resumed > 0 { parts.append("\(Format.plural(resumed, "clip")) already had proxies") }
        if skippedCount > 0 { parts.append("\(Format.plural(skippedCount, "card")) already proxied") }
        return parts.joined(separator: " · ")
    }

    var body: some View {
        BannerLayout(symbol: symbol, color: color, title: title, subtitle: subtitle,
                     profileName: profileName, profileSummary: profileSummary)
    }
}

/// The user stopped the render: neutral, never "complete" or "failed".
private struct CancelledBanner: View {
    let finished: Int
    let notRendered: Int
    var profileName: String? = nil
    var profileSummary: String? = nil

    var body: some View {
        BannerLayout(
            symbol: "stop.circle.fill", color: .orange, title: "Render Cancelled",
            subtitle: "\(Format.plural(finished, "clip")) finished · \(notRendered) not rendered",
            profileName: profileName, profileSummary: profileSummary,
            note: notRendered > 0
                ? "Finished proxies are kept. Resume Remaining renders only the clips that didn't finish."
                : nil
        )
    }
}

private struct BannerLayout: View {
    let symbol: String
    let color: Color
    let title: String
    let subtitle: String
    var profileName: String?
    var profileSummary: String?
    var note: String? = nil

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
                    .monospacedDigit()
                if let profileName {
                    // Same "Name · spec" form as the main window's Output box.
                    Text(([profileName] + [profileSummary].compactMap { $0 }).joined(separator: " · "))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let note {
                    Text(note)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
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
    var cancelled: Bool = false

    var body: some View {
        SectionCard(
            title: "Timeline Results",
            symbol: "list.bullet.rectangle",
            trailing: "\(results.count)"
        ) {
            VStack(spacing: 0) {
                ForEach(Array(results.enumerated()), id: \.element.id) { index, result in
                    ResultRow(result: result, cancelled: cancelled)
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
    var cancelled: Bool = false

    /// Green only when every clip verified; amber when some did (or the user
    /// stopped it); red when none did.
    private var tone: Chip.Tone {
        if result.isFullyVerified { return .success }
        if cancelled || result.outputClipCount > 0 { return .warning }
        return .danger
    }

    /// Errors that only restate the cancel (nothing rendered / nothing to
    /// verify). Real failures (Resolve still rendering, queue setup) always show.
    static func isBenignCancelError(_ error: String) -> Bool {
        error.hasPrefix("Cancelled before rendering started")
            || error.hasPrefix("No proxy passed verification")
    }

    private var icon: String {
        switch tone {
        case .success: return "checkmark.circle.fill"
        case .warning: return cancelled ? "stop.circle.fill" : "exclamationmark.circle.fill"
        default: return "xmark.circle.fill"
        }
    }

    var body: some View {
        HStack(alignment: .top, spacing: Spacing.sm) {
            Image(systemName: icon)
                .foregroundStyle(tone.foreground)
                .padding(.top, 2)

            VStack(alignment: .leading, spacing: 2) {
                Text(result.timelineName)
                    .font(.body)
                    .fontWeight(.medium)
                Text(result.cameraLabel)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                if let error = result.error, !(cancelled && Self.isBenignCancelError(error)) {
                    Text(error)
                        .font(.caption)
                        .foregroundStyle(.red)
                        .lineLimit(2)
                }
                if let failed = result.failedClips, !failed.isEmpty {
                    if cancelled {
                        Text("\(Format.plural(failed.count, "clip")) not rendered (cancelled)")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    } else {
                        FailedClipsList(lines: failed)
                    }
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
                    tone: tone,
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
            Text("\(Format.plural(lines.count, "clip")) failed verification — render again to retry \(lines.count == 1 ? "it" : "them")")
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
            symbol: "checkmark.circle",
            tone: .secondary,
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
                        Chip(text: Format.plural(card.clipCount, "clip"), tone: .neutral, monospacedDigits: true)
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
