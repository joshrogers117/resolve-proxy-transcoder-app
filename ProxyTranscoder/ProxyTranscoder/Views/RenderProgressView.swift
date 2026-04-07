import SwiftUI

struct RenderProgressView: View {
    @Environment(AppState.self) private var appState

    var body: some View {
        VStack(spacing: 32) {
            Spacer()

            // Main progress
            VStack(spacing: 16) {
                Image(systemName: "film.stack")
                    .font(.system(size: 48))
                    .foregroundStyle(.tint)

                Text("Rendering Proxies")
                    .font(.title2)
                    .fontWeight(.semibold)

                ProgressView(value: Double(appState.renderProgress), total: 100)
                    .progressViewStyle(.linear)
                    .frame(maxWidth: 400)

                Text("\(appState.renderProgress)%")
                    .font(.system(.title, design: .rounded))
                    .fontWeight(.bold)
                    .monospacedDigit()

                Text(appState.renderMessage)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
            }

            // Timeline list
            if !appState.renderTimelines.isEmpty {
                GroupBox("Timelines") {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(appState.renderTimelines, id: \.name) { timeline in
                            HStack {
                                Image(systemName: "film")
                                    .foregroundStyle(.secondary)

                                VStack(alignment: .leading, spacing: 2) {
                                    Text(timeline.name)
                                        .font(.headline)
                                    Text("\(timeline.cameraLabel) - \(timeline.resolution) @ \(fpsLabel(timeline.fps))")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }

                                Spacer()

                                Text("\(timeline.clipCount) clips")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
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

    private func fpsLabel(_ fps: Double) -> String {
        if fps == fps.rounded() {
            return "\(Int(fps))fps"
        }
        return String(format: "%.2ffps", fps)
    }
}
