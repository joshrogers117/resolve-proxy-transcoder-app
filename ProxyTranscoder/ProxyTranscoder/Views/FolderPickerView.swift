import SwiftUI
import AppKit

struct FolderPickerView: View {
    @Environment(AppState.self) private var appState
    @State private var selectedURL: URL?
    @State private var isDragOver = false

    var body: some View {
        VStack(spacing: Spacing.xl) {
            Spacer()

            hero

            dropZone
                .frame(maxWidth: 560, minHeight: 140)
                .onDrop(of: [.fileURL], isTargeted: $isDragOver) { providers in
                    guard let provider = providers.first else { return false }
                    _ = provider.loadObject(ofClass: URL.self) { url, _ in
                        guard let url, url.hasDirectoryPath else { return }
                        DispatchQueue.main.async { selectedURL = url }
                    }
                    return true
                }

            HStack(spacing: Spacing.md) {
                Button("Choose Folder…") { chooseFolder() }
                    .buttonStyle(.bordered)
                    .controlSize(.large)

                Button {
                    guard let url = selectedURL else { return }
                    Task { await appState.scan(folder: url) }
                } label: {
                    Label("Scan", systemImage: "magnifyingglass")
                        .frame(minWidth: 100)
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .disabled(selectedURL == nil)
                .keyboardShortcut(.defaultAction)
            }

            Spacer()
        }
        .padding(Spacing.xxl)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var hero: some View {
        VStack(spacing: Spacing.md) {
            Image(systemName: "film.stack")
                .font(.system(size: 56))
                .foregroundStyle(.tint)
                .symbolRenderingMode(.hierarchical)

            VStack(spacing: Spacing.xs) {
                Text("Proxy Transcoder")
                    .font(.system(.largeTitle, design: .rounded))
                    .fontWeight(.bold)

                Text("Select a folder of camera cards to scan and transcode.")
                    .font(.title3)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
            }
        }
    }

    private var dropZone: some View {
        RoundedRectangle(cornerRadius: Radius.lg, style: .continuous)
            .strokeBorder(
                isDragOver ? Color.accentColor : Color(nsColor: .separatorColor),
                style: StrokeStyle(lineWidth: isDragOver ? 2 : 1.5, dash: [8, 5])
            )
            .background(
                RoundedRectangle(cornerRadius: Radius.lg, style: .continuous)
                    .fill(isDragOver ? Color.accentColor.opacity(0.08) : Color.clear)
            )
            .overlay {
                if let url = selectedURL {
                    HStack(spacing: Spacing.md) {
                        Image(systemName: "folder.fill")
                            .font(.title2)
                            .foregroundStyle(.tint)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(url.lastPathComponent)
                                .font(.headline)
                            Text(url.path)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                                .truncationMode(.middle)
                                .textSelection(.enabled)
                        }
                        Spacer()
                        Button {
                            selectedURL = nil
                        } label: {
                            Image(systemName: "xmark.circle.fill")
                                .foregroundStyle(.tertiary)
                        }
                        .buttonStyle(.plain)
                        .help("Clear selection")
                    }
                    .padding(Spacing.lg)
                } else {
                    VStack(spacing: Spacing.sm) {
                        Image(systemName: "arrow.down.doc")
                            .font(.title2)
                            .foregroundStyle(.secondary)
                        Text("Drop a folder here")
                            .font(.headline)
                            .foregroundStyle(.secondary)
                        Text("or use Choose Folder below")
                            .font(.caption)
                            .foregroundStyle(.tertiary)
                    }
                    .padding(Spacing.lg)
                }
            }
            .animation(.easeInOut(duration: 0.15), value: isDragOver)
    }

    private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.title = "Select Camera Card Folder"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = false

        if panel.runModal() == .OK, let url = panel.url {
            selectedURL = url
        }
    }
}
