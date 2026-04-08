import SwiftUI

struct ResultsSummaryView: View {
    @Environment(AppState.self) private var appState

    private var results: [RenderResultItem] {
        appState.renderResult?.results ?? []
    }

    private var successCount: Int {
        results.filter(\.success).count
    }

    private var failCount: Int {
        results.filter { !$0.success }.count
    }

    private var skippedCards: [SkippedCardInfo] {
        appState.preflightResult?.skippedCards ?? []
    }

    var body: some View {
        VStack(spacing: 0) {
            // Header
            VStack(spacing: 12) {
                Image(systemName: failCount == 0 ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                    .font(.system(size: 48))
                    .foregroundStyle(failCount == 0 ? .green : .orange)

                Text("Render Complete")
                    .font(.title2)
                    .fontWeight(.semibold)

                if let renderResult = appState.renderResult {
                    HStack(spacing: 16) {
                        Text("\(renderResult.totalRendered) clips rendered")
                        if !skippedCards.isEmpty {
                            Text("\(skippedCards.count) cards skipped")
                                .foregroundStyle(.orange)
                        }
                    }
                    .foregroundStyle(.secondary)
                }
            }
            .padding(.top, 32)
            .padding(.bottom, 20)

            Divider()

            // Results list
            List {
                if !results.isEmpty {
                    Section("Rendered") {
                        ForEach(results) { result in
                            HStack {
                                Image(systemName: result.success ? "checkmark.circle.fill" : "xmark.circle.fill")
                                    .foregroundStyle(result.success ? .green : .red)

                                VStack(alignment: .leading, spacing: 2) {
                                    Text(result.timelineName)
                                        .font(.headline)
                                    Text(result.cameraLabel)
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }

                                Spacer()

                                VStack(alignment: .trailing, spacing: 2) {
                                    Text("\(result.outputClipCount)/\(result.sourceClipCount) clips")
                                        .font(.subheadline)

                                    if let outputDir = result.outputDir {
                                        Text(URL(fileURLWithPath: outputDir).lastPathComponent)
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                    }

                                    if let error = result.error {
                                        Text(error)
                                            .font(.caption)
                                            .foregroundStyle(.red)
                                    }
                                }
                            }
                            .padding(.vertical, 4)
                        }
                    }
                }

                if !skippedCards.isEmpty {
                    Section("Skipped (Already Proxied)") {
                        ForEach(skippedCards) { card in
                            HStack {
                                Image(systemName: "arrow.right.circle")
                                    .foregroundStyle(.orange)

                                VStack(alignment: .leading, spacing: 2) {
                                    Text(card.cardId)
                                        .font(.headline)
                                    Text(card.cameraLabel)
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }

                                Spacer()

                                Text("\(card.clipCount) clips")
                                    .font(.subheadline)
                                    .foregroundStyle(.secondary)
                            }
                            .padding(.vertical, 4)
                        }
                    }
                }
            }
            .listStyle(.inset)

            Divider()

            // Bottom bar
            HStack {
                if let firstOutput = results.first(where: { $0.success })?.outputDir {
                    Button("Reveal in Finder") {
                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: firstOutput)
                    }
                    .buttonStyle(.bordered)
                }

                Spacer()

                Button("New Job") {
                    appState.reset()
                }
                .buttonStyle(.borderedProminent)
            }
            .padding()
        }
    }
}
