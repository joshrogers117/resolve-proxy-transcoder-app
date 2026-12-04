import SwiftUI

struct RenderProgressView: View {
    @Environment(AppState.self) private var appState

    /// Resolve is importing media / building timelines / staging LUTs:
    /// no job has started and nothing has been reported yet.
    private var isPreparing: Bool {
        appState.renderJobs.isEmpty && appState.renderProgress == 0
    }

    private var cancelling: Bool { appState.userRequestedCancel }

    var body: some View {
        ScrollView {
            VStack(spacing: Spacing.lg) {
                overallCard

                if !appState.renderJobs.isEmpty {
                    jobsCard
                }
            }
            .padding(Spacing.lg)
        }
        .scrollBounceBehavior(.basedOnSize)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            actionBar
        }
    }

    // MARK: - Overall card

    private var overallCard: some View {
        VStack(alignment: .leading, spacing: Spacing.md) {
            HStack(spacing: Spacing.md) {
                Image(systemName: "film.stack")
                    .font(.system(size: 28))
                    .foregroundStyle(.tint)
                    .symbolRenderingMode(.hierarchical)

                VStack(alignment: .leading, spacing: 2) {
                    Text(cancelling ? "Cancelling Render" : (isPreparing ? "Preparing Render" : "Rendering Proxies"))
                        .font(.title3)
                        .fontWeight(.semibold)
                    Text(appState.renderMessage.isEmpty
                         ? "Importing clips and building timelines in Resolve…"
                         : appState.renderMessage)
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }

                Spacer()

                if !isPreparing {
                    Text("\(appState.renderProgress)%")
                        .font(.system(size: 30, weight: .bold, design: .rounded))
                        .fontWeight(.bold)
                        .monospacedDigit()
                        .foregroundStyle(.tint)
                }
            }

            if isPreparing {
                // Indeterminate: nothing is measurable until the first job starts.
                ProgressView()
                    .progressViewStyle(.linear)
            } else {
                ProgressView(value: Double(appState.renderProgress), total: 100)
                    .progressViewStyle(.linear)
            }

            // The render speed is shown on the active timeline row; the ETA
            // stays up between ticks that don't report one.
            if let eta = appState.renderEtaSeconds, eta > 0, !cancelling {
                HStack(spacing: Spacing.sm) {
                    Chip(text: formatEta(eta), symbol: "clock", tone: .neutral, monospacedDigits: true)
                    Spacer()
                }
            }
        }
        .cardStyle()
    }

    // MARK: - Jobs card

    private var jobsCard: some View {
        SectionCard(
            title: "Timelines",
            symbol: "list.bullet.rectangle",
            trailing: "\(appState.renderJobs.count)"
        ) {
            VStack(spacing: 0) {
                ForEach(Array(appState.renderJobs.enumerated()), id: \.element.id) { index, job in
                    JobRow(job: job)
                        .padding(.vertical, Spacing.sm)
                    if index < appState.renderJobs.count - 1 {
                        Divider()
                    }
                }
            }
        }
    }

    // MARK: - Action bar

    private var actionBar: some View {
        HStack {
            if let profile = appState.selectedProfile {
                Text(profile.name)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            Spacer()
            Button(role: .destructive) {
                Task { await appState.cancelRender() }
            } label: {
                if cancelling {
                    HStack(spacing: Spacing.xs) {
                        ProgressView().controlSize(.small)
                        Text("Cancelling…")
                    }
                    .frame(minWidth: 120)
                } else {
                    Label("Cancel Render", systemImage: "stop.fill")
                        .frame(minWidth: 120)
                }
            }
            .buttonStyle(.bordered)
            .controlSize(.large)
            .tint(.red)
            .disabled(cancelling)
            .help(cancelling ? "Waiting for Resolve to stop. Finished proxies are kept."
                             : "Stop rendering. Finished proxies are kept; resume later.")
        }
        .padding(.horizontal, Spacing.lg)
        .padding(.vertical, Spacing.md)
        .background(.bar)
        .overlay(Divider(), alignment: .top)
    }

    private func formatEta(_ seconds: Int) -> String {
        if seconds < 60 { return "< 1 min remaining" }
        let hours = seconds / 3600
        let minutes = (seconds % 3600) / 60
        if hours > 0 { return "\(hours)h \(minutes)m remaining" }
        return "\(minutes)m remaining"
    }
}

struct JobRow: View {
    let job: JobProgress

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.xs) {
            HStack(spacing: Spacing.sm) {
                Image(systemName: statusIcon)
                    .foregroundStyle(statusColor)

                Text(job.name)
                    .font(.body)
                    .fontWeight(.medium)
                    .lineLimit(1)
                    .truncationMode(.middle)

                Spacer()

                trailingInfo
            }

            if job.status == "rendering" {
                ProgressView(value: Double(job.pct), total: 100)
                    .progressViewStyle(.linear)
                    .tint(.accentColor)
            }
        }
    }

    @ViewBuilder
    private var trailingInfo: some View {
        switch job.status {
        case "rendering":
            HStack(spacing: Spacing.xs) {
                Text("\(job.pct)%")
                    .font(.subheadline)
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
                if let fps = job.renderFps, fps > 0 {
                    Chip(text: String(format: "%.1f fps", fps), tone: .accent, monospacedDigits: true)
                }
            }
        case "complete":
            if let time = job.timeTakenSeconds, time > 0 {
                Chip(text: formatDuration(time), symbol: "clock", tone: .success, monospacedDigits: true)
            } else {
                Chip(text: "Complete", symbol: "checkmark", tone: .success)
            }
        case "failed":
            Chip(text: "Failed", symbol: "xmark", tone: .danger)
        default:
            Chip(text: "Queued", symbol: "clock", tone: .neutral)
        }
    }

    private var statusIcon: String {
        switch job.status {
        case "complete": return "checkmark.circle.fill"
        case "rendering": return "arrow.trianglehead.2.clockwise"
        case "failed": return "xmark.circle.fill"
        default: return "clock"
        }
    }

    private var statusColor: Color {
        switch job.status {
        case "complete": return .green
        case "rendering": return .accentColor
        case "failed": return .red
        default: return .secondary
        }
    }

    private func formatDuration(_ seconds: Double) -> String {
        let mins = Int(seconds) / 60
        let secs = Int(seconds) % 60
        if mins > 0 { return "\(mins)m \(secs)s" }
        return "\(secs)s"
    }
}
