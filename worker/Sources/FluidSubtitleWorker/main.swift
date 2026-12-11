import FluidAudio
import Foundation

struct Request: Decodable { let wav: String }
struct Reply: Encodable {
    let ok: Bool
    let text: String?
    let words: [WordTiming]?
    let seconds: Double?
    let error: String?
}

func send<T: Encodable>(_ reply: T) throws {
    var data = try JSONEncoder().encode(reply)
    data.append(0x0a)
    try FileHandle.standardOutput.write(contentsOf: data)
}

@main struct FluidSubtitleWorker {
    static func main() async {
        do {
            try await run()
        } catch {
            let message = "Recognition worker: \(error.localizedDescription)\n"
            FileHandle.standardError.write(Data(message.utf8))
            exit(1)
        }
    }

    private static func run() async throws {
        guard CommandLine.arguments.count == 2 else {
            throw NSError(domain: "Usage: FluidSubtitleWorker models-directory", code: 1)
        }
        let offline = ProcessInfo.processInfo.environment["HF_HUB_OFFLINE", default: "0"].lowercased()
        ModelHub.offlineMode = ["1", "true", "yes", "on"].contains(offline)
        // The model stays loaded for the lifetime of this worker. Every file gets
        // fresh decoder state, so recognition context cannot leak between files.
        let modelDirectory = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
            .appendingPathComponent(Repo.parakeetV2.folderName, isDirectory: true)
        let models = try await AsrModels.downloadAndLoad(to: modelDirectory, version: .v2)
        let manager = AsrManager(config: ASRConfig(tdtConfig: TdtConfig(blankId: AsrModelVersion.v2.blankId)))
        try await manager.loadModels(models)
        try send(["ready": true])
        while let line = readLine() {
            do {
                let request = try JSONDecoder().decode(Request.self, from: Data(line.utf8))
                var state = TdtDecoderState.make(decoderLayers: await manager.decoderLayerCount)
                let started = ProcessInfo.processInfo.systemUptime
                let result = try await manager.transcribe(URL(fileURLWithPath: request.wav), decoderState: &state)
                let seconds = ProcessInfo.processInfo.systemUptime - started
                let words = buildWordTimings(from: result.tokenTimings ?? [])
                guard result.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !words.isEmpty else {
                    throw NSError(domain: "Nonempty transcript has no word timestamps", code: 2)
                }
                try send(Reply(ok: true, text: result.text, words: words, seconds: seconds, error: nil))
            } catch {
                try send(Reply(ok: false, text: nil, words: nil, seconds: nil, error: error.localizedDescription))
            }
        }
        await manager.cleanup()
    }
}
