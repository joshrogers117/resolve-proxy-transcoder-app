import SwiftUI

struct RenderProgressView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(spacing: 24) {
            Spacer()

            // Main progress
            VStack(spacing: 12) {
                Image(systemName: "film.stack")
                    .font(.system(size: 48))
                    .foregroundStyle(.tint)

                Text("Rendering Proxies")
                    .font(.title2)
                    .fontWeight(.semibold)

                ProgressView(value: Double(appState.renderProgress), total: 100)
                    .progressViewStyle(.linear)
                    .frame(maxWidth: 400)

                HStack(spacing: 16) {
                    Text("\(appState.renderProgress)%")
                        .font(.system(.title, design: .rounded))
                        .fontWeight(.bold)
                        .monospacedDigit()

                    if let eta = appState.renderEtaSeconds, eta > 0 {
                        Text(formatEta(eta))
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                            .monospacedDigit()
                    }
                }

                // Active render FPS
                if let activeJob = appState.renderJobs.first(where: { $0.status == "rendering" }),
                   let fps = activeJob.renderFps, fps > 0 {
                    Text(String(format: "%.1f fps", fps))
                        .font(.system(.body, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
            }

            // Per-job progress
            if !appState.renderJobs.isEmpty {
                GroupBox("Timelines") {
                    VStack(alignment: .leading, spacing: 10) {
                        ForEach(appState.renderJobs) { job in
                            JobRow(job: job)
                        }
                    }
                    .padding(.vertical, 4)
                }
                .frame(maxWidth: 500)
            }

            Spacer()

            // Cancel button
            Button("Cancel Render") {
                Task {
                    await appState.cancelRender()
                }
            }
            .buttonStyle(.bordered)
            .foregroundStyle(.red)
            .padding(.bottom)
        }
        .padding()
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func formatEta(_ seconds: Int) -> String {
        if seconds < 60 {
            return "< 1 min remaining"
        }
        let hours = seconds / 3600
        let minutes = (seconds % 3600) / 60
        if hours > 0 {
            return "\(hours)h \(minutes)m remaining"
        }
        return "\(minutes)m remaining"
    }
}

struct JobRow: View {
    let job: JobProgress

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Image(systemName: statusIcon)
                    .foregroundStyle(statusColor)

                Text(job.name)
                    .font(.headline)

                Spacer()

                if job.status == "rendering" {
                    Text("\(job.pct)%")
                        .font(.subheadline)
                        .monospacedDigit()
                        .foregroundStyle(.secondary)

                    if let fps = job.renderFps, fps > 0 {
                        Text(String(format: "%.1f fps", fps))
                            .font(.caption)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(.quaternary)
                            .cornerRadius(4)
                    }
                } else if job.status == "complete" {
                    if let time = job.timeTakenSeconds, time > 0 {
                        Text(formatDuration(time))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }

            if job.status == "rendering" {
                ProgressView(value: Double(job.pct), total: 100)
                    .progressViewStyle(.linear)
                    .tint(.accentColor)
            }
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
        if mins > 0 {
            return "\(mins)m \(secs)s"
        }
        return "\(secs)s"
    }
}
