import Foundation
import Combine
import CryptoKit

final class Batch: ObservableObject {
    @Published private(set) var running = false
    @Published private(set) var stopping = false
    @Published private(set) var status = "Ready"
    @Published private(set) var log = ""
    var onExit: ((Int32) -> Void)?
    var onLine: ((String) -> Void)?
    private var process: Process?
    private var summary: String?
    private var runnerReady = false
    private let launcher: URL

    init(launcher: URL) { self.launcher = launcher }

    func start(folder: URL, exclusions: String, state override: URL? = nil) {
        guard process == nil else { return }
        log = ""
        summary = nil
        runnerReady = false
        let root = folder.standardizedFileURL.resolvingSymlinksInPath()
        do {
            guard try root.resourceValues(forKeys: [.isDirectoryKey]).isDirectory == true else {
                throw Problem("Choose a folder that exists and is mounted.")
            }
            guard FileManager.default.isReadableFile(atPath: launcher.path) else {
                throw Problem("Cannot read the subtitle launcher: \(launcher.path)")
            }
            let parent = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                                     appropriateFor: nil, create: true)
            let key = SHA256.hash(data: Data(root.path.utf8)).map { String(format: "%02x", $0) }.joined()
            let state = override ?? parent.appendingPathComponent("Subtitle Folder/Batches/\(key)")
            var args = [launcher.path, root.path, "--state", state.path]
            for name in exclusions.split(whereSeparator: { $0 == "," || $0.isNewline }) {
                let trimmed = name.trimmingCharacters(in: .whitespaces)
                guard !trimmed.isEmpty else { continue }
                guard !trimmed.contains("/"), trimmed != ".", trimmed != ".." else {
                    throw Problem("Enter folder names separated by commas, without paths.")
                }
                args.append("--exclude-dir=\(trimmed)")
            }
            let child = Process()
            let output = Pipe()
            child.executableURL = URL(fileURLWithPath: "/bin/bash")
            child.arguments = args
            child.currentDirectoryURL = launcher.deletingLastPathComponent()
            var env = ProcessInfo.processInfo.environment
            // Finder launches do not inherit the interactive shell's Homebrew PATH.
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + (env["PATH"] ?? "")
            child.environment = env
            child.standardOutput = output
            child.standardError = output
            child.standardInput = FileHandle.nullDevice
            try child.run()
            process = child
            running = true
            status = "Starting…"
            let input = output.fileHandleForReading
            DispatchQueue.global(qos: .utility).async { [weak self] in
                var pending = Data()
                while true {
                    let data = input.availableData
                    if data.isEmpty { break }
                    pending.append(data)
                    if let newline = pending.lastIndex(of: 10) {
                        let chunk = String(decoding: pending[...newline], as: UTF8.self)
                        pending.removeSubrange(...newline)
                        DispatchQueue.main.async { [weak self] in self?.receive(chunk) }
                    }
                }
                if !pending.isEmpty {
                    let chunk = String(decoding: pending, as: UTF8.self)
                    DispatchQueue.main.async { [weak self] in self?.receive(chunk) }
                }
                child.waitUntilExit()
                let code = child.terminationStatus
                DispatchQueue.main.async { [weak self] in self?.finish(code) }
            }
        } catch {
            status = "Couldn’t start"
            log = error.localizedDescription
            onExit?(1)
        }
    }

    func stop() {
        guard let process, process.isRunning, !stopping else { return }
        stopping = true
        status = "Stopping…"
        if runnerReady { interrupt(process) }
    }

    private func interrupt(_ process: Process) {
        if Darwin.kill(process.processIdentifier, SIGINT) != 0 {
            stopping = false
            status = "Couldn’t send stop. See the run log."
        }
    }

    private func receive(_ text: String) {
        log = String((log + text).suffix(24_000))
        for line in text.split(whereSeparator: \.isNewline).map(String.init) {
            if let end = line.firstIndex(of: "]") {
                let message = line[line.index(after: end)...].trimmingCharacters(in: .whitespaces)
                if message.hasPrefix("Finished.") {
                    summary = message.replacingOccurrences(of: " Use --retry-failed to retry unchanged failures.", with: "")
                }
                if !runnerReady, message.hasPrefix("Scanning volume ") {
                    runnerReady = true
                    if stopping, let process, process.isRunning { interrupt(process) }
                }
                if !stopping, (message.hasPrefix("Waiting for ") || message.hasPrefix("Preflight:")) {
                    status = message
                } else if !stopping, message.hasPrefix("["), let progressEnd = message.firstIndex(of: "]") {
                    status = "Processing " + message[message.index(after: message.startIndex)..<progressEnd]
                }
            }
            onLine?(line)
        }
    }

    private func finish(_ code: Int32) {
        let wasStopping = stopping
        process = nil
        running = false
        stopping = false
        if code == 0 { status = summary ?? "Finished" }
        else if code == 130 || (wasStopping && code == SIGINT) { status = "Stopped. Start again to resume." }
        else { status = "Run failed (exit \(code)). See the log below." }
        onExit?(code)
    }

    private struct Problem: LocalizedError {
        let message: String
        init(_ message: String) { self.message = message }
        var errorDescription: String? { message }
    }
}
