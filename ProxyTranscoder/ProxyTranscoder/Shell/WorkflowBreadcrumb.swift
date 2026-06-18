import SwiftUI

struct WorkflowPhase: Identifiable, Hashable {
    let id: String
    let label: String
    let symbol: String

    static let select = WorkflowPhase(id: "select", label: "Select", symbol: "folder")
    static let scan = WorkflowPhase(id: "scan", label: "Scan", symbol: "magnifyingglass")
    static let organize = WorkflowPhase(id: "organize", label: "Organize", symbol: "folder.badge.gearshape")
    static let preflight = WorkflowPhase(id: "preflight", label: "Preflight", symbol: "checklist")
    static let render = WorkflowPhase(id: "render", label: "Render", symbol: "film.stack")

    static let all: [WorkflowPhase] = [.select, .scan, .organize, .preflight, .render]
}

extension WorkflowStep {
    var phase: WorkflowPhase {
        switch self {
        case .folderSelection, .error: return .select
        case .scanning, .scanResults: return .scan
        case .reorganizing, .reorganizeComplete: return .organize
        case .preflighting, .preflightResults: return .preflight
        case .rendering, .renderComplete: return .render
        }
    }
}

struct WorkflowBreadcrumb: View {
    @Environment(AppState.self) private var appState

    private var currentPhaseIndex: Int {
        WorkflowPhase.all.firstIndex(of: appState.step.phase) ?? 0
    }

    var body: some View {
        HStack(spacing: Spacing.xs) {
            ForEach(Array(WorkflowPhase.all.enumerated()), id: \.element.id) { index, phase in
                PhaseChip(
                    phase: phase,
                    state: state(for: phase, index: index),
                    onTap: { appState.navigate(toPhase: phase) }
                )
                if index < WorkflowPhase.all.count - 1 {
                    Image(systemName: "chevron.compact.right")
                        .font(.caption)
                        .foregroundStyle(.tertiary)
                }
            }
        }
    }

    private func state(for phase: WorkflowPhase, index: Int) -> PhaseChip.PhaseState {
        if index == currentPhaseIndex { return .current }
        // "Completed" reflects work actually done, not merely reachability —
        // so the optional Organize step isn't shown as done just because the
        // user has scanned. Reachable-but-not-done phases stay .upcoming but
        // remain clickable (see PhaseChip.isClickable).
        if appState.isCompleted(phase) { return .completed }
        return .upcoming
    }
}

private struct PhaseChip: View {
    enum PhaseState { case completed, current, upcoming }

    let phase: WorkflowPhase
    let state: PhaseState
    let onTap: () -> Void

    @Environment(AppState.self) private var appState

    private var isClickable: Bool {
        state != .current && appState.canNavigateBack && appState.isAccessible(phase)
    }

    private var helpText: String {
        guard isClickable else { return "" }
        return state == .completed ? "Go back to \(phase.label)" : "Go to \(phase.label)"
    }

    private var foreground: Color {
        switch state {
        case .current: return .accentColor
        case .completed: return .primary
        case .upcoming: return .secondary
        }
    }

    private var background: some ShapeStyle {
        switch state {
        case .current: return AnyShapeStyle(Color.accentColor.opacity(0.15))
        case .completed: return AnyShapeStyle(Color.clear)
        case .upcoming: return AnyShapeStyle(Color.clear)
        }
    }

    var body: some View {
        Button(action: onTap) {
            HStack(spacing: Spacing.xs) {
                Image(systemName: phase.symbol)
                Text(phase.label)
                    .fontWeight(state == .current ? .semibold : .regular)
            }
            .font(.subheadline)
            .foregroundStyle(foreground)
            .padding(.horizontal, Spacing.sm)
            .padding(.vertical, 4)
            .background(background, in: Capsule())
            .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .disabled(!isClickable)
        .help(helpText)
    }
}
