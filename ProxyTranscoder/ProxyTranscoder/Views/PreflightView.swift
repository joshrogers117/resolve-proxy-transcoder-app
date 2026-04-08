import SwiftUI
import AppKit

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

                        // Skipped cards
                        if let skipped = pf.skippedCards, !skipped.isEmpty {
                            GroupBox {
                                VStack(alignment: .leading, spacing: 8) {
                                    ForEach(skipped) { card in
                                        HStack {
                                            Image(systemName: "checkmark.circle.fill")
                                                .foregroundStyle(.green)
                                            VStack(alignment: .leading, spacing: 2) {
                                                Text("\(card.cameraLabel) \(card.cardId)")
                                                    .font(.body)
                                                Text("\(card.clipCount) clips — \(card.reason)")
                                                    .font(.caption)
                                                    .foregroundStyle(.secondary)
                                            }
                                            Spacer()
                                        }
                                    }
                                }
                                .padding(.vertical, 4)
                            } label: {
                                Label("Skipped Cards", systemImage: "arrow.right.circle")
                            }
                        }

                        // Output routing
                        GroupBox("Output") {
                            VStack(alignment: .leading, spacing: 12) {
                                HStack {
                                    Image(systemName: "folder")
                                    Text(pf.outputPath)
                                        .font(.system(.body, design: .monospaced))
                                        .lineLimit(1)
                                        .truncationMode(.middle)
                                    Spacer()
                                }

                                HStack(spacing: 12) {
                                    Text("Proxy Destination:")
                                        .font(.subheadline)
                                    Picker("", selection: Bindable(appState).outputMode) {
                                        Text("Next to Source").tag("sibling")
                                        Text("Custom Folder").tag("custom_root")
                                    }
                                    .pickerStyle(.segmented)
                                    .frame(maxWidth: 300)
                                }

                                if appState.outputMode == "custom_root" {
                                    VStack(alignment: .leading, spacing: 6) {
                                        HStack {
                                            Text(appState.customOutputPath ?? "No folder selected")
                                                .font(.system(.body, design: .monospaced))
                                                .foregroundStyle(appState.customOutputPath != nil ? .primary : .secondary)
                                                .lineLimit(1)
                                                .truncationMode(.middle)
                                            Spacer()
                                            Button("Choose...") {
                                                let panel = NSOpenPanel()
                                                panel.canChooseFiles = false
                                                panel.canChooseDirectories = true
                                                panel.allowsMultipleSelection = false
                                                panel.prompt = "Select Proxy Output Folder"
                                                if panel.runModal() == .OK, let url = panel.url {
                                                    appState.customOutputPath = url.path
                                                }
                                            }
                                            .buttonStyle(.bordered)
                                        }

                                        if let error = appState.customOutputError {
                                            Label(error, systemImage: "exclamationmark.triangle.fill")
                                                .font(.caption)
                                                .foregroundStyle(.red)
                                        }
                                    }
                                    .padding(.leading, 4)
                                }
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
                    .disabled(!appState.canStartRender)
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
