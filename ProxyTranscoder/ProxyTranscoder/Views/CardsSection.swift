import SwiftUI
import AppKit

/// Source folder + its camera cards: include/exclude, proxy status, review
/// flags, and a one-click inspector with every clip.
struct SourceCardsSection: View {
    @Environment(AppState.self) private var appState
    @State private var inspectedCard: CardInfo?
    @State private var showUndoConfirm = false
    /// Taller cap for the card list when the window is taller than default.
    var maxListHeight: CGFloat = 236

    /// Cards grouped by camera (the user's label first, else the detected one).
    /// Groups and cards that need attention come first, so nothing flagged is
    /// hidden below the fold.
    private var groups: [(camera: String, cards: [CardInfo])] {
        Dictionary(grouping: appState.cards) { card in
            displayCamera(for: card)
        }
        .map { (camera: $0.key, cards: $0.value.sorted { lhs, rhs in
            let l = needsAttention(lhs), r = needsAttention(rhs)
            if l != r { return l }
            return lhs.displayLabel.localizedStandardCompare(rhs.displayLabel) == .orderedAscending
        }) }
        .sorted { lhs, rhs in
            let l = lhs.cards.contains(where: needsAttention), r = rhs.cards.contains(where: needsAttention)
            if l != r { return l }
            // Unidentified last among equals, otherwise alphabetical.
            let lu = lhs.camera == "Unidentified", ru = rhs.camera == "Unidentified"
            if lu != ru { return ru }
            return lhs.camera.localizedStandardCompare(rhs.camera) == .orderedAscending
        }
    }

    private func needsAttention(_ card: CardInfo) -> Bool {
        (card.needsReviewFlag && !appState.hasLabel(source: card.assignmentKey))
            || card.collisionWarning != nil
            || (card.detection?.confidence == "conflicting" && !appState.hasLabel(source: card.assignmentKey))
    }

    private func displayCamera(for card: CardInfo) -> String {
        let assigned = appState.cameraAssignments[card.assignmentKey] ?? ""
        if !assigned.isEmpty { return assigned }
        let label = card.cameraLabel.isEmpty ? card.cameraType : card.cameraLabel
        return label.replacingOccurrences(of: "_", with: " ")
    }

    private static let rowHeight: CGFloat = 40
    private static let headerHeight: CGFloat = 26

    private var listHeight: CGFloat {
        let natural = CGFloat(appState.cards.count) * Self.rowHeight
            + CGFloat(groups.count) * Self.headerHeight + 4
        return min(natural, max(236, maxListHeight))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
                .padding(.horizontal, Spacing.md)
                .padding(.top, Spacing.md)
                .padding(.bottom, Spacing.sm + 2)
            Divider()
            cardList
            Divider()
            footer
                .padding(.horizontal, Spacing.md)
                .padding(.vertical, Spacing.sm)
        }
        .groupBox()
        .sheet(item: $inspectedCard) { card in
            CardInspectorSheet(cardSource: card.assignmentKey)
                .environment(appState)
        }
    }

    // MARK: Header

    private var header: some View {
        HStack(spacing: Spacing.sm) {
            Image(systemName: "folder.fill")
                .font(.title3)
                .foregroundStyle(.tint)
            VStack(alignment: .leading, spacing: 1) {
                Button {
                    if let path = appState.selectedFolder?.path {
                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: path)
                    }
                } label: {
                    Text(appState.selectedFolder?.lastPathComponent ?? "Folder")
                        .font(.headline)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
                .buttonStyle(.plain)
                .help("Reveal in Finder")
                Text(Format.path(appState.selectedFolder?.deletingLastPathComponent().path ?? ""))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            .layoutPriority(1)

            Spacer(minLength: Spacing.sm)

            Button {
                Task { await appState.rescan() }
            } label: {
                Image(systemName: "arrow.clockwise")
            }
            .controlSize(.small)
            .disabled(!appState.canChangeFolder)
            .help("Rescan this folder (picks up cards added since the last scan)")

            Button("Change…") { appState.chooseFolderAndScan() }
                .controlSize(.small)
                .disabled(!appState.canChangeFolder)
                .help("Open another folder (⌘O)")

            organizeButton
        }
    }

    @ViewBuilder
    private var organizeButton: some View {
        let needsReview = appState.needsReviewCardCount > 0
        Group {
            if let log = appState.detectedReorgLog {
                Menu {
                    Button("Undo Last Reorganization…") { showUndoConfirm = true }
                } label: {
                    Text("Organize…")
                } primaryAction: {
                    Task { await appState.openReorganize() }
                }
                .menuStyle(.button)
                .fixedSize()
                .confirmationDialog(
                    "Undo the previous reorganization?",
                    isPresented: $showUndoConfirm,
                    titleVisibility: .visible
                ) {
                    Button("Undo Reorganization", role: .destructive) {
                        Task { await appState.undoReorganize(logPath: log.logPath) }
                    }
                    Button("Cancel", role: .cancel) {}
                } message: {
                    Text("\(Format.plural(log.moveCount ?? 0, "folder")) will move back to where they were.")
                }
            } else {
                Button("Organize…") { Task { await appState.openReorganize() } }
            }
        }
        .controlSize(.small)
        .overlay(alignment: .topTrailing) {
            if needsReview {
                Circle()
                    .fill(.orange)
                    .frame(width: 8, height: 8)
                    .overlay(Circle().strokeBorder(.background, lineWidth: 1.5))
                    .offset(x: 3, y: -3)
            }
        }
        .help(needsReview
              ? "\(Format.plural(appState.needsReviewCardCount, "card")) need a camera label before footage can be organized"
              : "Move cards into Job / Date / Videos / Camera folders")
    }

    // MARK: List

    private var cardList: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 0, pinnedViews: [.sectionHeaders]) {
                ForEach(groups, id: \.camera) { group in
                    Section {
                        ForEach(group.cards) { card in
                            CardRow(card: card, spec: card.specDisplay) { inspectedCard = card }
                                .frame(height: Self.rowHeight)
                        }
                    } header: {
                        groupHeader(group.camera, count: group.cards.count)
                    }
                }
            }
            .padding(.bottom, 4)
        }
        .frame(height: listHeight)
        .scrollBounceBehavior(.basedOnSize)
    }

    private func groupHeader(_ camera: String, count: Int) -> some View {
        HStack(spacing: 6) {
            Image(systemName: symbol(for: camera))
                .font(.caption)
                .foregroundStyle(.secondary)
            Text(camera)
                .font(.caption.weight(.semibold))
                .foregroundStyle(.secondary)
            Text("\(count)")
                .font(.caption2.weight(.medium))
                .monospacedDigit()
                .foregroundStyle(.tertiary)
            Spacer()
        }
        .padding(.horizontal, Spacing.md)
        .frame(height: Self.headerHeight)
        .background(.background.opacity(0.92))
    }

    private func symbol(for camera: String) -> String {
        let lower = camera.lowercased()
        if lower.hasPrefix("iphone") { return "iphone" }
        if lower.hasPrefix("ipad") { return "ipad" }
        if lower == "unidentified" { return "questionmark.circle" }
        return "video"
    }

    // MARK: Footer

    private var footer: some View {
        HStack(spacing: Spacing.sm) {
            Text("\(appState.selectedCardCount) of \(Format.plural(appState.cards.count, "card")) · \(Format.plural(appState.selectedClipCount, "clip"))")
                .font(.caption)
                .foregroundStyle(.secondary)
                .monospacedDigit()
                .lineLimit(1)

            HStack(spacing: 2) {
                Button("All") { appState.selectAllCards() }
                    .disabled(appState.allCardsSelected)
                Text("/").foregroundStyle(.tertiary)
                Button("None") { appState.deselectAllCards() }
                    .disabled(appState.selectedCardCount == 0)
            }
            .buttonStyle(.link)
            .font(.caption)

            Spacer(minLength: Spacing.xs)

            if appState.isSyncingResolve {
                HStack(spacing: 5) {
                    ProgressView().controlSize(.mini)
                    Text("Reading Resolve specs…")
                }
                .font(.caption)
                .foregroundStyle(.secondary)
                .help("DaVinci Resolve is reading each clip's frame rate, size and camera. You can keep working.")
            } else if appState.skippedInCameraProxyCount > 0 {
                Text("\(appState.skippedInCameraProxyCount) in-camera proxies skipped")
                    .font(.caption)
                    .foregroundStyle(.tertiary)
                    .lineLimit(1)
                    .help(inCameraProxyHelp)
            } else if appState.resolveSynced {
                Label("Resolve specs read", systemImage: "checkmark")
                    .font(.caption)
                    .foregroundStyle(.tertiary)
            }
        }
    }

    private var inCameraProxyHelp: String {
        let lines = appState.skippedInCameraProxies.map {
            "\(URL(fileURLWithPath: $0.folder).lastPathComponent): \($0.count)"
        }
        return (["Only camera originals are transcoded. Skipped camera-written proxies:"] + lines)
            .joined(separator: "\n")
    }
}

// MARK: - Card row

private struct CardRow: View {
    @Environment(AppState.self) private var appState
    let card: CardInfo
    /// Computed once when the list builds the row, so hover redraws don't
    /// re-aggregate every clip's specs.
    let spec: CardSpecSummary?
    let inspect: () -> Void
    @State private var isHovering = false

    private var included: Binding<Bool> {
        Binding(
            get: { appState.isCardSelected(card) },
            set: { _ in appState.toggleCardSelection(card) }
        )
    }

    private var isIncluded: Bool { appState.isCardSelected(card) }
    /// Unticked cards dim their text, never the checkbox (it stays clearly
    /// visible and clickable in dark mode).
    private var dimmed: Double { isIncluded ? 1 : 0.5 }

    private var assignedLabel: String? {
        let label = appState.cameraAssignments[card.assignmentKey] ?? ""
        return label.isEmpty ? nil : label
    }

    private var isConflicting: Bool { card.detection?.confidence == "conflicting" }

    private var flagged: Bool {
        (card.needsReviewFlag && assignedLabel == nil) || card.collisionWarning != nil
            || (isConflicting && assignedLabel == nil)
    }

    private var flagHelp: String {
        var lines: [String] = []
        if card.needsReviewFlag && assignedLabel == nil {
            lines.append(humanReason(card.reviewReason ?? "") + " It still transcodes; label the camera to organize it.")
        } else if isConflicting && assignedLabel == nil {
            let candidates = (card.detection?.candidates ?? []).map(\.cameraLabel)
            lines.append("Detection disagreed" + (candidates.isEmpty ? "" : " (\(candidates.joined(separator: " vs ")))")
                         + ". Open the card to confirm its camera.")
        }
        if let collision = card.collisionWarning { lines.append(collision) }
        return lines.joined(separator: "\n")
    }

    private var detectedLabel: String {
        let label = card.detection?.cameraLabel ?? card.cameraLabel
        return (label.isEmpty ? card.cameraType : label).replacingOccurrences(of: "_", with: " ")
    }

    var body: some View {
        HStack(spacing: Spacing.sm) {
            Toggle("Include \(card.displayLabel)", isOn: included)
                .toggleStyle(.checkbox)
                .labelsHidden()

            VStack(alignment: .leading, spacing: 0) {
                Text(card.displayLabel)
                    .font(.body.weight(.medium))
                    .lineLimit(1)
                    .truncationMode(.middle)
                if let spec {
                    Text(spec.summary)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                        .lineLimit(1)
                        .help(spec.help)
                }
            }
            .layoutPriority(1)
            .opacity(dimmed)

            if let assignedLabel {
                Chip(text: assignedLabel, symbol: "tag.fill", tone: .accent)
                    .help("Labeled by you (detected as \(detectedLabel))")
                    .opacity(dimmed)
            }

            if flagged {
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .help(flagHelp)
            }

            Spacer(minLength: Spacing.xs)

            Text(Format.plural(card.clipCount, "clip"))
                .font(.caption)
                .foregroundStyle(.secondary)
                .monospacedDigit()
                .opacity(dimmed)

            ProxyStatusPill(card: card)
                .frame(minWidth: 70, alignment: .trailing)
                .opacity(dimmed)

            Button(action: inspect) {
                Image(systemName: "info.circle")
                    .font(.body)
                    .foregroundStyle(isHovering ? Color.accentColor : Color.secondary)
            }
            .buttonStyle(.plain)
            .help("Clips, specs and camera label")
        }
        .padding(.horizontal, Spacing.md)
        .frame(maxHeight: .infinity)
        .background(isHovering ? Color.primary.opacity(0.04) : .clear)
        .contentShape(Rectangle())
        .onHover { isHovering = $0 }
        .onTapGesture(count: 2, perform: inspect)
    }
}

struct ProxyStatusPill: View {
    let card: CardInfo

    private var conflictHelp: String {
        let n = card.proxyConflictCount ?? 0
        let proxied = card.proxiedCount > 0
            ? "\(card.proxiedCount) of \(card.clipCount) clips already have proxies. "
            : ""
        return proxied + "\(Format.plural(n, "clip")) already \(n == 1 ? "has" : "have") a finished proxy with the same name in this destination that belongs to another clip (different length, frame rate or age). They're left alone and skipped; turn on “Re-render proxied clips” to replace them."
    }

    var body: some View {
        if card.proxyStatus == "complete" || (card.proxyStatus == nil && card.alreadyProxied) {
            Chip(text: "Proxied", symbol: "checkmark", tone: .success)
                .help("Every clip already has a finished proxy")
        } else if (card.proxyConflictCount ?? 0) > 0 {
            Chip(text: "Conflict", symbol: "exclamationmark.octagon", tone: .danger)
                .help(conflictHelp)
        } else if card.proxiedCount > 0 {
            Chip(text: "\(card.proxiedCount)/\(card.clipCount)", symbol: "circle.lefthalf.filled",
                 tone: .warning, monospacedDigits: true)
                .help("\(card.proxiedCount) of \(card.clipCount) clips have proxies. Render finishes the rest.")
        } else if (card.proxyBadCount ?? 0) > 0 {
            Chip(text: "Redo", symbol: "exclamationmark.triangle", tone: .warning)
                .help("Unfinished proxies from an earlier render are replaced at render start.")
        } else {
            HStack(spacing: 4) {
                Circle().fill(Color.secondary.opacity(0.4)).frame(width: 6, height: 6)
                Text("New")
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            .help("No proxies yet")
        }
    }
}

// MARK: - Card inspector

/// Every clip on one card, its specs, proxy state, and the camera label.
struct CardInspectorSheet: View {
    @Environment(AppState.self) private var appState
    @Environment(\.dismiss) private var dismiss
    let cardSource: String
    @State private var labelText: String = ""

    private var card: CardInfo? {
        appState.cards.first { $0.assignmentKey == cardSource }
    }

    var body: some View {
        VStack(spacing: 0) {
            if let card {
                header(card)
                Divider()
                labelRow(card)
                    .padding(.horizontal, Spacing.lg)
                    .padding(.vertical, Spacing.md)
                Divider()
                clipTable(card)
            } else {
                ContentUnavailableView("Card not found", systemImage: "sdcard")
            }
            Divider()
            HStack {
                if let card {
                    Button("Reveal Card in Finder") {
                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: card.cardPath)
                    }
                }
                Spacer()
                // Escape closes without saving a half-typed label.
                Button("Cancel") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .opacity(0)
                    .frame(width: 0, height: 0)
                    .accessibilityHidden(true)
                Button("Done") {
                    commitPendingLabel()
                    dismiss()
                }
                .keyboardShortcut(.defaultAction)
                .help(hasPendingLabel ? "Save the camera label and close" : "Close")
            }
            .padding(Spacing.md)
        }
        .frame(minWidth: 520, idealWidth: 560, minHeight: 420, idealHeight: 480)
        .onAppear { labelText = appState.cameraAssignments[cardSource] ?? "" }
    }

    private func header(_ card: CardInfo) -> some View {
        HStack(alignment: .top, spacing: Spacing.md) {
            Image(systemName: "sdcard.fill")
                .font(.title2)
                .foregroundStyle(.tint)
            VStack(alignment: .leading, spacing: 3) {
                Text(card.displayLabel)
                    .font(.title3.weight(.semibold))
                HStack(spacing: Spacing.xs) {
                    Text(card.cameraLabel.replacingOccurrences(of: "_", with: " "))
                        .foregroundStyle(.secondary)
                    if let confidence = card.detection?.confidence {
                        Chip(text: confidence.capitalized,
                             tone: ["definitive", "strong"].contains(confidence) ? .neutral : .warning)
                            .help(evidenceHelp(card))
                    }
                    ProxyStatusPill(card: card)
                }
                .font(.callout)
                Text(Format.path(card.cardPath))
                    .font(.caption)
                    .foregroundStyle(.tertiary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .textSelection(.enabled)
            }
            Spacer()
            Text(Format.plural(card.clipCount, "clip"))
                .font(.callout)
                .foregroundStyle(.secondary)
                .monospacedDigit()
        }
        .padding(Spacing.lg)
    }

    /// "Detection confidence: Strong" + each piece of evidence.
    private func evidenceHelp(_ card: CardInfo) -> String {
        guard let detection = card.detection else { return "" }
        var lines = ["Detection confidence: \(detection.confidence.capitalized)"]
        for item in detection.evidence {
            let method = item.method.replacingOccurrences(of: "_", with: " ")
            lines.append("• \(method): \(item.source) (\(item.confidence))")
        }
        if detection.evidence.isEmpty { lines.append("No evidence details were reported.") }
        if let reason = detection.conflictReason, !reason.isEmpty { lines.append("Conflict: \(reason)") }
        return lines.joined(separator: "\n")
    }

    private func suggestions(_ card: CardInfo) -> [String] {
        var seen = Set<String>()
        var out: [String] = []
        let raw = [card.suggestedLabel ?? ""] + (card.candidates ?? []).map(\.cameraLabel)
        for label in raw {
            let trimmed = label.trimmingCharacters(in: .whitespaces)
            if !trimmed.isEmpty, trimmed != "Unidentified", seen.insert(trimmed).inserted {
                out.append(trimmed)
            }
        }
        return Array(out.prefix(3))
    }

    private func labelRow(_ card: CardInfo) -> some View {
        VStack(alignment: .leading, spacing: Spacing.sm) {
            if card.needsReviewFlag && !appState.hasLabel(source: cardSource) {
                Label(humanReason(card.reviewReason ?? ""), systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let conflicts = card.proxyConflictCount, conflicts > 0 {
                Label("\(Format.plural(conflicts, "clip")) already \(conflicts == 1 ? "has" : "have") a finished proxy of the same name in this destination that belongs to another clip. \(conflicts == 1 ? "It's" : "They're") left alone unless you turn on “Re-render proxied clips”.",
                      systemImage: "exclamationmark.octagon.fill")
                    .font(.caption)
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let collision = card.collisionWarning {
                Label(collision, systemImage: "square.on.square")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack(spacing: Spacing.sm) {
                Text("Camera label")
                    .font(.callout)
                TextField(card.cameraLabel, text: $labelText)
                    .textFieldStyle(.roundedBorder)
                    .frame(maxWidth: 180)
                    .onSubmit { save() }
                ForEach(suggestions(card), id: \.self) { label in
                    Button(label) { labelText = label; save() }
                        .controlSize(.small)
                }
                Spacer(minLength: 0)
                if appState.hasLabel(source: cardSource) {
                    Button("Reset") {
                        labelText = ""
                        appState.assignCamera(source: cardSource, label: "")
                    }
                    .controlSize(.small)
                }
                Button("Save") { save() }
                    .controlSize(.small)
                    .disabled(labelText.trimmingCharacters(in: .whitespaces)
                              == (appState.cameraAssignments[cardSource] ?? ""))
            }
            Text("Names the camera folder when organizing and routes this card's proxies. Letters, numbers and _ . + - only; spaces become underscores (“FX6 A” → FX6_A).")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private func save() {
        appState.assignCamera(source: cardSource, label: labelText)
    }

    private var hasPendingLabel: Bool {
        let typed = labelText.trimmingCharacters(in: .whitespaces)
        return !typed.isEmpty && typed != (appState.cameraAssignments[cardSource] ?? "")
    }

    /// Done keeps a label that was typed but not yet saved.
    private func commitPendingLabel() {
        if hasPendingLabel { save() }
    }

    private func clipTable(_ card: CardInfo) -> some View {
        Table(card.clips) {
            TableColumn("Filename") { clip in
                Text(clip.filename)
                    .font(.system(.callout, design: .monospaced))
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(clip.path)
            }
            .width(min: 120, ideal: 170)
            TableColumn("Res") { clip in
                if let r = clip.resolution { Text(r.replacingOccurrences(of: "x", with: "×")).monospacedDigit() }
                else { Text("—").foregroundStyle(.tertiary) }
            }
            .width(min: 70, ideal: 84)
            TableColumn("FPS") { clip in
                if let f = clip.fps { Text(Format.fps(f)).monospacedDigit() }
                else { Text("—").foregroundStyle(.tertiary) }
            }
            .width(min: 40, ideal: 50)
            TableColumn("Audio") { clip in
                if let ch = clip.audioChannels, ch > 0 { Text("\(ch) ch").monospacedDigit() }
                else { Text("—").foregroundStyle(.tertiary) }
            }
            .width(min: 40, ideal: 48)
            TableColumn("Codec") { clip in
                if let c = clip.codec { Text(c).lineLimit(1) }
                else { Text(clip.extension.uppercased()).foregroundStyle(.secondary) }
            }
            .width(min: 60, ideal: 90)
            TableColumn("Proxy") { clip in
                switch clip.proxyState {
                case "ok":
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                        .help("Has a finished proxy")
                case "bad" where clip.proxyConflict == true:
                    Image(systemName: "exclamationmark.octagon.fill")
                        .foregroundStyle(.red)
                        .help("Conflict: " + (clip.proxyProblem ?? "a finished proxy with this name belongs to another clip")
                              + ". It's kept and this clip is skipped unless you turn on “Re-render proxied clips”.")
                case "bad":
                    Image(systemName: "exclamationmark.triangle.fill")
                        .foregroundStyle(.orange)
                        .help((clip.proxyProblem ?? "Unusable proxy") + ". It will be replaced when you render.")
                default:
                    Text("—").foregroundStyle(.tertiary)
                }
            }
            .width(min: 38, ideal: 44)
        }
    }
}

// MARK: - Card spec summary

extension CardInfo {
    /// The most frequent value; ties go to the one seen first in `clips`
    /// order, so the summary never flips between renders.
    private static func mostCommon<T: Hashable>(_ values: [T]) -> T? {
        var counts: [T: Int] = [:]
        var order: [T] = []
        for v in values {
            if counts[v] == nil { order.append(v) }
            counts[v, default: 0] += 1
        }
        var best: T?
        var bestCount = 0
        for v in order where counts[v, default: 0] > bestCount {
            best = v
            bestCount = counts[v, default: 0]
        }
        return best
    }

    private static func distinct<T: Hashable>(_ values: [T]) -> [T] {
        var seen: Set<T> = []
        return values.filter { seen.insert($0).inserted }
    }

    private var specResolutions: [String] { clips.compactMap(\.resolution).filter { !$0.isEmpty } }
    private var specFrameRates: [Double] { clips.compactMap(\.fps).filter { $0 > 0 } }

    /// Clips disagree on frame size or frame rate.
    var hasMixedSpecs: Bool {
        Self.distinct(specResolutions).count > 1 || Self.distinct(specFrameRates).count > 1
    }

    /// specSummary + its tooltip in one value (nil when there's no summary),
    /// for rows that compute it once instead of on every redraw.
    var specDisplay: CardSpecSummary? {
        guard let summary = specSummary else { return nil }
        return CardSpecSummary(summary: summary, help: specHelp ?? summary)
    }

    /// The card's most common clip spec, e.g. "8.6K · 23.976 · 4ch", with
    /// "+ mixed" when its clips differ in size or rate (nil when the scan
    /// couldn't read any of size, frame rate or audio).
    var specSummary: String? {
        var parts: [String] = []
        if let res = Self.mostCommon(specResolutions) {
            parts.append(Format.rasterShort(res))
        }
        if let fps = Self.mostCommon(specFrameRates) {
            parts.append(Format.fps(fps))
        }
        if let ch = Self.mostCommon(clips.compactMap(\.audioChannels).filter { $0 > 0 }) {
            parts.append("\(ch)ch")
        }
        guard !parts.isEmpty else { return nil }
        return parts.joined(separator: " · ") + (hasMixedSpecs ? " + mixed" : "")
    }

    /// Full-size tooltip from the same aggregated specs:
    /// "8640×5760 · 23.976 fps · 4 ch · X-OCN ST", plus every size and rate
    /// on the card when they differ.
    var specHelp: String? {
        var parts: [String] = []
        if let r = Self.mostCommon(specResolutions) {
            parts.append(r.replacingOccurrences(of: "x", with: "×"))
        }
        if let f = Self.mostCommon(specFrameRates) { parts.append("\(Format.fps(f)) fps") }
        if let ch = Self.mostCommon(clips.compactMap(\.audioChannels).filter { $0 > 0 }) {
            parts.append("\(ch) ch")
        }
        if let codec = Self.mostCommon(clips.compactMap(\.codec).filter { !$0.isEmpty }) {
            parts.append(codec)
        }
        guard !parts.isEmpty else { return nil }
        var lines = [parts.joined(separator: " · ")]
        let sizes = Self.distinct(specResolutions)
        if sizes.count > 1 {
            lines.append("Sizes: " + sizes.map { $0.replacingOccurrences(of: "x", with: "×") }
                .joined(separator: ", "))
        }
        let rates = Self.distinct(specFrameRates)
        if rates.count > 1 {
            lines.append("Frame rates: " + rates.map { Format.fps($0) }.joined(separator: ", "))
        }
        return lines.joined(separator: "\n")
    }
}

/// A card's compact clip spec line and its full tooltip.
struct CardSpecSummary: Equatable {
    let summary: String
    let help: String
}

// MARK: - Group box style

extension View {
    /// A calm grouped container used by every section of the main window.
    func groupBox() -> some View {
        self
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color(nsColor: .controlBackgroundColor).opacity(0.7),
                        in: RoundedRectangle(cornerRadius: Radius.md, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: Radius.md, style: .continuous)
                    .strokeBorder(Color(nsColor: .separatorColor), lineWidth: 0.5)
            )
    }
}
