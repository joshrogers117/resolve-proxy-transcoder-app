import SwiftUI

struct PreflightView: View {
    @Environment(AppState.self) private var appState

    private var preflight: PreflightResult? { appState.preflightResult }

    var body: some View {
        VStack(spacing: 0) {
            // Header
            HStack {
                Button {
                    appState.step = .scanResults
                } label: {
                    Label("Back", systemImage: "chevron.left")
                }
                .buttonStyle(.borderless)

                Spacer()

                if let pf = preflight {
                    Label(
                        pf.passed ? "Preflight Passed" : "Preflight Failed",
                        systemImage: pf.passed ? "checkmark.circle.fill" : "xmark.circle.fill"
                    )
                    .font(.headline)
                    .foregroundStyle(pf.passed ? .green : .red)
                }
            }
            .padding()

            Divider()

            if let pf = preflight {
                ScrollView {
                    VStack(alignment: .leading, spacing: 20) {
                        // Summary cards
                        HStack(spacing: 16) {
                            StatCard(title: "Cards", value: "\(pf.totalCards)", icon: "sdcard")
                            StatCard(title: "Clips", value: "\(pf.totalClips)", icon: "film")
                            StatCard(
                                title: "Est. Size",
                                value: String(format: "%.1f GB", pf.estimatedSizeGb),
                                icon: "internaldrive"
                            )
                            StatCard(
                                title: "Available",
                                value: String(format: "%.1f GB", pf.availableSizeGb),
                                icon: "externaldrive"
                            )
                        }

                        // Camera summary
                        if !pf.cameraSummary.isEmpty {
                            GroupBox("Cameras") {
                                VStack(alignment: .leading, spacing: 6) {
                                    ForEach(pf.cameraSummary.sorted(by: { $0.key < $1.key }), id: \.key) { camera, count in
                                        HStack {
                                            Label(camera.replacingOccurrences(of: "_", with: " "), systemImage: "camera")
                                            Spacer()
                                            Text("\(count) clips")
                                                .foregroundStyle(.secondary)
                                        }
                                    }
                                }
                                .padding(.vertical, 4)
                            }
                        }

                        // Warnings
                        if !pf.warnings.isEmpty {
                            GroupBox {
                                VStack(alignment: .leading, spacing: 8) {
                                    ForEach(pf.warnings, id: \.self) { warning in
                                        Label(warning, systemImage: "exclamationmark.triangle.fill")
                                            .foregroundStyle(.orange)
                                    }
                                }
                                .padding(.vertical, 4)
                            } label: {
                                Label("Warnings", systemImage: "exclamationmark.triangle")
                            }
                        }

                        // Errors
                        if !pf.errors.isEmpty {
                            GroupBox {
                                VStack(alignment: .leading, spacing: 8) {
                                    ForEach(pf.errors, id: \.self) { error in
                                        Label(error, systemImage: "xmark.circle.fill")
                                            .foregroundStyle(.red)
                                    }
                                }
                                .padding(.vertical, 4)
                            } label: {
                                Label("Errors", systemImage: "xmark.circle")
                            }
                        }

                        // Output path
                        GroupBox("Output") {
                            HStack {
                                Image(systemName: "folder")
                                Text(pf.outputPath)
                                    .font(.system(.body, design: .monospaced))
                                    .lineLimit(1)
                                    .truncationMode(.middle)
                                Spacer()
                            }
                            .padding(.vertical, 4)
                        }
                    }
                    .padding()
                }

                // Bottom bar
                Divider()
                HStack {
                    Spacer()
                    Button("Start Render") {
                        Task {
                            await appState.startRender()
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(!pf.passed)
                }
                .padding()
            }
        }
    }
}

struct StatCard: View {
    let title: String
    let value: String
    let icon: String

    var body: some View {
        VStack(spacing: 6) {
            Image(systemName: icon)
                .font(.title2)
                .foregroundStyle(.secondary)
            Text(value)
                .font(.title3)
                .fontWeight(.semibold)
            Text(title)
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding()
        .background(.quaternary)
        .cornerRadius(8)
    }
}
