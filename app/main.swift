import SwiftUI
import AppKit

final class Lifecycle: NSObject, NSApplicationDelegate {
    weak var batch: Batch?
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let batch, batch.running else { return .terminateNow }
        batch.onExit = { _ in sender.reply(toApplicationShouldTerminate: true) }
        batch.stop()
        return .terminateLater
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}

struct SubtitleFolderApp: App {
    @NSApplicationDelegateAdaptor(Lifecycle.self) private var lifecycle
    @StateObject private var batch = Batch(launcher: URL(fileURLWithPath:
        Bundle.main.bundleURL.appendingPathComponent("Contents/Resources/runner/subtitle-folder").path))

    var body: some Scene {
        Window("Subtitle Folder", id: "main") {
            FolderView(batch: batch)
                .onAppear { lifecycle.batch = batch }
        }
        .defaultSize(width: 650, height: 455)
    }
}

struct FolderView: View {
    @ObservedObject var batch: Batch
    @AppStorage("folderPath") private var path = ""
    @AppStorage("excludedFolderNames") private var exclusions = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Create SRT subtitles beside your media files.")
                .foregroundStyle(.secondary)
            HStack(spacing: 12) {
                Button("Choose Folder…", action: choose)
                    .disabled(batch.running)
                Text(path.isEmpty ? "No folder selected" : path)
                    .lineLimit(1).truncationMode(.middle)
                    .foregroundStyle(.secondary)
                    .help(path)
                Spacer()
            }
            VStack(alignment: .leading, spacing: 5) {
                Text("Exclude folders (optional)").font(.subheadline.weight(.medium))
                TextField("Folder names separated by commas", text: $exclusions)
                    .disabled(batch.running)
                Text("Matching names are skipped at any depth.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            HStack(spacing: 12) {
                Button("Start Subtitling") {
                    batch.start(folder: URL(fileURLWithPath: path), exclusions: exclusions)
                }
                .buttonStyle(.borderedProminent)
                .disabled(path.isEmpty || batch.running)
                Button("Stop") { batch.stop() }
                    .disabled(!batch.running || batch.stopping)
                if batch.running { ProgressView().controlSize(.small) }
                Text(batch.status).font(.callout).foregroundStyle(.secondary)
                Spacer()
            }
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 0) {
                        Text(batch.log.isEmpty ? "Run progress will appear here." : batch.log)
                            .font(.system(.caption, design: .monospaced))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        Color.clear.frame(height: 1).id("log-end")
                    }
                    .padding(10)
                }
                .background(.quaternary.opacity(0.4), in: RoundedRectangle(cornerRadius: 8))
                .onChange(of: batch.log) { proxy.scrollTo("log-end", anchor: .bottom) }
            }
        }
        .padding(22)
        .frame(minWidth: 550, minHeight: 360)
    }

    private func choose() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "Choose Folder"
        if !path.isEmpty { panel.directoryURL = URL(fileURLWithPath: path) }
        if panel.runModal() == .OK, let url = panel.url { path = url.path }
    }
}

SubtitleFolderApp.main()
