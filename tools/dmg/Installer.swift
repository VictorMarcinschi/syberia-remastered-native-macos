// The app of the disk image and the zip (tools/dmg/make_dmg.sh): the installer
// wizard. Started with --prepare or --play it has no window: it sets the game up
// or starts it for a launcher (tools/recomplauncher.py, recomplauncher.json).
// It holds no game files: it asks for your GOG copy and FMOD for Mac, copies
// its toolchain (this repository's scripts, a Python and innoextract) into
// ~/Library/Application Support/SyberiaNative-install, and runs
// tools/install.sh there, which builds the game into /Applications.
import AppKit
import SwiftUI

let unityVersion = "2022.3.62f2"
let fmodPage = URL(string: "https://www.fmod.com/download")!
let unityTerms = URL(string: "https://unity.com/legal/terms-of-service")!

/// The folder a launcher gives the game for everything it writes.
let launcherData: URL? = ProcessInfo.processInfo.environment["RECOMPLAUNCHER_DATA"]
    .flatMap { $0.hasPrefix("/") ? URL(fileURLWithPath: $0) : nil }

/// Become tools/recomplauncher.py, run from the app (nothing is written in it).
func runLauncherScript(_ args: [String]) -> Never {
    let tools = (Bundle.main.resourceURL ?? Bundle.main.bundleURL).appendingPathComponent("toolchain")
    let python = tools.appendingPathComponent("python/bin/python3").path
    let argv = [python, "-I", "-B", tools.appendingPathComponent("tools/recomplauncher.py").path] + args
    var c = argv.map { strdup($0) }
    c.append(nil)
    execv(python, &c)
    FileHandle.standardError.write(Data("could not start \(python): \(String(cString: strerror(errno)))\n".utf8))
    exit(1)
}

// MARK: - model

struct Check: Identifiable {
    let id: String
    var ok: Bool
    var message: String
}

enum Page { case welcome, requirements, files, installing, done, failed }

/// Something the finished install no longer needs, offered for the Trash.
struct CleanItem: Identifiable {
    let id: String
    let title: String
    let path: String
    let detail: String
    var selected: Bool
    var size: Int64?
    var removed = false
    var error: String?
}

/// Runs a script of the toolchain, line by line.
final class ScriptRun {
    let process = Process()
    private var buffer = Data()

    init(script: URL, args: [String], env: [String: String], cwd: URL,
         line: @escaping (String) -> Void, exit: @escaping (Int32) -> Void) throws {
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        process.arguments = [script.path] + args
        var e = ProcessInfo.processInfo.environment
        e["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        e.merge(env) { $1 }
        process.environment = e
        process.currentDirectoryURL = cwd
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        process.standardInput = FileHandle.nullDevice
        pipe.fileHandleForReading.readabilityHandler = { [weak self] h in
            let d = h.availableData
            guard let self, !d.isEmpty else { return }
            self.buffer.append(d)
            // a carriage return ends a line too (innoextract redraws its progress bar)
            while let nl = self.buffer.firstIndex(where: { $0 == 10 || $0 == 13 }) {
                let s = String(decoding: self.buffer[self.buffer.startIndex..<nl], as: UTF8.self)
                self.buffer.removeSubrange(self.buffer.startIndex...nl)
                DispatchQueue.main.async { line(ScriptRun.plain(s)) }
            }
        }
        process.terminationHandler = { p in
            pipe.fileHandleForReading.readabilityHandler = nil
            let rest = pipe.fileHandleForReading.readDataToEndOfFile()
            let tail = String(decoding: rest, as: UTF8.self)
            DispatchQueue.main.async {
                for s in tail.split(whereSeparator: { $0 == "\n" || $0 == "\r" }) { line(ScriptRun.plain(String(s))) }
                exit(p.terminationStatus)
            }
        }
        try process.run()
    }

    /// Without terminal colours.
    static func plain(_ s: String) -> String {
        s.replacingOccurrences(of: "\u{1B}\\[[0-9;]*[A-Za-z]", with: "", options: .regularExpression)
    }
}

@MainActor
final class Installer: ObservableObject {
    @Published var page: Page = .welcome
    @Published var checks: [Check] = []
    @Published var checking = false
    @Published var gameFolder: URL?
    @Published var fmodFile: URL?
    @Published var unityApp: URL?
    @Published var cleanAfter = true
    @Published var log: [String] = []
    @Published var step = 0
    @Published var stepTitle = ""
    @Published var stepFraction = 0.0   // within the step, when it reports it
    @Published var started = Date()
    @Published var appPath = ""
    @Published var errors: [String] = []
    @Published var unityDownloading = false
    @Published var unityProgress = 0.0
    @Published var unityStatus = ""
    @Published var cancelling = false
    @Published var cleanItems: [CleanItem] = []
    var unityPath: String?
    var downloadedUnity = false

    let fm = FileManager.default
    let work = launcherData?.appendingPathComponent("build")
        ?? FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/SyberiaNative-install")
    var toolchain: URL { work.appendingPathComponent("toolchain") }
    var run: ScriptRun?
    var activity: NSObjectProtocol?

    // the stages of tools/install.sh, with rough minutes for the progress bar
    let stages: [(String, Double)] = [
        ("Checking this Mac", 0.1), ("Adding FMOD for Mac", 0.1), ("Extracting your game", 8),
        ("Building the IL2CPP runtime", 1), ("Building the runtime reference", 3),
        ("Matching runtime functions", 6), ("Translating the game code to arm64", 12),
        ("Converting the shaders to Metal", 8), ("Putting the app together", 1),
    ]
    var progress: Double {
        let total = stages.map(\.1).reduce(0, +)
        let done = stages.prefix(max(step - 1, 0)).map(\.1).reduce(0, +)
        let current = step >= 1 && step <= stages.count ? stages[step - 1].1 * stepFraction : 0
        return min((done + current) / total, 1)
    }

    var destination: String {
        if let d = launcherData { return d.path }
        return fm.isWritableFile(atPath: "/Applications") ? "/Applications"
            : fm.homeDirectoryForCurrentUser.appendingPathComponent("Applications").path
    }

    var allChecksOK: Bool { !checks.isEmpty && checks.allSatisfy(\.ok) }

    var env: [String: String] {
        var e: [String: String] = [:]
        if let u = unityApp { e["UNITY_EDITOR"] = u.path }
        return e
    }

    init() {
        let dl = fm.homeDirectoryForCurrentUser.appendingPathComponent("Downloads/fmodstudioapi20221mac-installer.dmg")
        if fm.fileExists(atPath: dl.path) { fmodFile = dl }
        // for working on the wizard: SYBERIA_INSTALLER_PREVIEW=installing|done shows
        // that page with made-up progress (nothing is run, built or removed)
        switch ProcessInfo.processInfo.environment["SYBERIA_INSTALLER_PREVIEW"] {
        case "installing":
            step = 7; stepTitle = stages[6].0; stepFraction = 0.5
            log = (1...400).map { "preview log line \($0): clang -O2 -c fns_\($0).c" }
            page = .installing
        case "done":
            appPath = "/Applications/SyberiaHD.app"
            let u = fm.homeDirectoryForCurrentUser
                .appendingPathComponent("Applications/Unity/Hub/Editor/\(unityVersion)/Unity.app").path
            if fm.fileExists(atPath: u) { unityPath = u }
            DispatchQueue.main.async { self.prepareCleanup(); self.page = .done }
        default: break
        }
    }

    /// The scripts run from a writable copy, without the disk image's quarantine.
    func prepareToolchain() throws {
        guard let src = Bundle.main.resourceURL?.appendingPathComponent("toolchain"),
              fm.fileExists(atPath: src.path) else {
            throw NSError(domain: "installer", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "The installer is incomplete (no toolchain)."])
        }
        try fm.createDirectory(at: work, withIntermediateDirectories: true)
        let newVersion = try? String(contentsOf: src.appendingPathComponent("VERSION"), encoding: .utf8)
        let oldVersion = try? String(contentsOf: toolchain.appendingPathComponent("VERSION"), encoding: .utf8)
        if newVersion != nil && newVersion == oldVersion { return }
        if fm.fileExists(atPath: toolchain.path) { try fm.removeItem(at: toolchain) }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/ditto")
        p.arguments = ["--noqtn", src.path, toolchain.path]
        try p.run()
        p.waitUntilExit()
        if p.terminationStatus != 0 {
            throw NSError(domain: "installer", code: 2,
                          userInfo: [NSLocalizedDescriptionKey: "Could not copy the toolchain to \(toolchain.path)."])
        }
    }

    func script(_ name: String) -> URL { toolchain.appendingPathComponent("tools/\(name)") }

    // MARK: requirements

    func runChecks() {
        checking = true
        do { try prepareToolchain() } catch {
            checks = [Check(id: "toolchain", ok: false, message: error.localizedDescription)]
            checking = false
            return
        }
        var found: [Check] = []
        run = try? ScriptRun(script: script("install.sh"), args: ["--check", "--work", work.path], env: env, cwd: work,
            line: { s in
                let parts = s.split(separator: " ", maxSplits: 3).map(String.init)
                if parts.count >= 3, parts[0] == "@@check" {
                    found.append(Check(id: parts[1], ok: parts[2] == "ok", message: parts.count > 3 ? parts[3] : ""))
                }
            },
            exit: { [weak self] _ in
                self?.checks = found
                self?.checking = false
                self?.run = nil
            })
        if run == nil { checking = false }
    }

    func installCommandLineTools() {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
        p.arguments = ["--install"]
        try? p.run()
    }

    func downloadUnity() {
        unityDownloading = true
        unityProgress = 0
        unityStatus = "Connecting to Unity's servers…"
        log = []
        // under a launcher Unity stays in its folder too
        let unity = launcherData?.appendingPathComponent("cache/unity")
        let args = unity.map { ["--downloads", $0.path + "/downloads", "--dest", $0.path + "/" + unityVersion] } ?? []
        run = try? ScriptRun(script: script("get_unity.sh"), args: args, env: [:], cwd: work,
            line: { [weak self] s in
                guard let self else { return }
                if s.hasPrefix("@@progress ") {
                    let n = s.split(separator: " ").compactMap { Double($0) }
                    if n.count == 2, n[1] > 0 {
                        self.unityProgress = n[0] / n[1]
                        self.unityStatus = String(format: "Downloading: %.1f of %.1f GB", n[0] / 1e9, n[1] / 1e9)
                    }
                } else {
                    self.log.append(s)
                    if s.hasPrefix("==> unpacking") { self.unityStatus = "Unpacking (a few minutes)…" }
                    if s.hasPrefix("error:") { self.unityStatus = String(s.dropFirst(7)) }
                }
            },
            exit: { [weak self] code in
                guard let self else { return }
                self.unityDownloading = false
                self.run = nil
                if code == 0, let unity { self.unityApp = unity.appendingPathComponent("\(unityVersion)/Unity.app") }
                if code == 0 { self.unityStatus = ""; self.downloadedUnity = true; self.runChecks() }
                else if code == 143 { self.unityStatus = "Download stopped; it resumes where it left off." }
            })
        if run == nil { unityDownloading = false }
    }

    func chooseUnity() {
        let panel = NSOpenPanel()
        panel.title = "Choose Unity \(unityVersion)"
        panel.allowedContentTypes = [.applicationBundle]
        panel.directoryURL = URL(fileURLWithPath: "/Applications")
        if panel.runModal() == .OK, let u = panel.url { unityApp = u; runChecks() }
    }

    // MARK: files

    enum GameKind { case installer, installed, none }

    func gameKind(_ url: URL?) -> GameKind {
        guard let url, let names = try? fm.contentsOfDirectory(atPath: url.path) else { return .none }
        if names.contains("SyberiaHD.exe") && names.contains("SyberiaHD_Data") { return .installed }
        if names.contains(where: { $0.hasPrefix("setup_syberia_-_remastered_") && $0.hasSuffix(".exe") }) { return .installer }
        return .none
    }

    func chooseGame() {
        let panel = NSOpenPanel()
        panel.title = "Choose the folder with your GOG copy of Syberia – Remastered"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        if panel.runModal() == .OK { gameFolder = panel.url }
    }

    func chooseFMOD() {
        let panel = NSOpenPanel()
        panel.title = "Choose FMOD Engine 2.02.21 for Mac (.dmg)"
        panel.canChooseDirectories = true
        panel.allowedContentTypes = [.diskImage, .folder]
        panel.directoryURL = fm.homeDirectoryForCurrentUser.appendingPathComponent("Downloads")
        if panel.runModal() == .OK { fmodFile = panel.url }
    }

    var filesOK: Bool { gameKind(gameFolder) != .none && fmodFile != nil }

    // MARK: install

    func install() {
        guard let game = gameFolder, let fmod = fmodFile else { return }
        do { try prepareToolchain() } catch { fail([error.localizedDescription]); return }
        log = []
        errors = []
        step = 0
        stepTitle = "Starting"
        started = Date()
        cancelling = false
        page = .installing
        activity = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiated, .idleSystemSleepDisabled], reason: "Building the game")
        var args = ["--game", game.path, "--fmod", fmod.path, "--work", work.path, "--dest", destination]
        if cleanAfter { args.append("--clean-after") }
        do {
            run = try ScriptRun(script: script("install.sh"), args: args, env: env, cwd: work,
                line: { [weak self] s in self?.handle(s) },
                exit: { [weak self] code in self?.finished(code) })
        } catch { fail([error.localizedDescription]) }
    }

    func handle(_ s: String) {
        if s.hasPrefix("@@step ") {
            let parts = s.split(separator: " ", maxSplits: 3).map(String.init)
            if parts.count == 4 { step = Int(parts[1]) ?? step; stepTitle = parts[3]; stepFraction = 0 }
        } else if s.hasPrefix("@@done ") {
            appPath = String(s.dropFirst(7))
        } else if s.hasPrefix("@@unity ") {
            unityPath = String(s.dropFirst(8))
        } else if s.hasPrefix("["), let r = s.range(of: #"\]\s+([0-9.]+)%"#, options: .regularExpression) {
            // innoextract's progress bar: "[====>    ]  42.0%  190 MiB/s"
            let pct = s[r].dropFirst().trimmingCharacters(in: .whitespaces).dropLast()
            stepFraction = (Double(pct) ?? 0) / 100
        } else if !s.isEmpty {
            if s.hasPrefix("error:") { errors.append(String(s.dropFirst(6)).trimmingCharacters(in: .whitespaces)) }
            log.append(s)
            if log.count > 4000 { log.removeFirst(log.count - 3000) }
        }
    }

    func finished(_ code: Int32) {
        run = nil
        if let a = activity { ProcessInfo.processInfo.endActivity(a); activity = nil }
        if code == 0 && !appPath.isEmpty { prepareCleanup(); page = .done }
        else if cancelling { page = .files }
        else { fail(errors.isEmpty ? ["The build stopped (exit code \(code)). The log has the details."] : errors) }
    }

    func fail(_ messages: [String]) {
        errors = messages
        page = .failed
    }

    func cancel() {
        cancelling = true
        run?.process.terminate()
    }

    func stopForQuit() {
        guard let p = run?.process, p.isRunning else { return }
        p.terminate()
        p.waitUntilExit()
    }

    // MARK: clean-up

    func prepareCleanup() {
        var items: [CleanItem] = []
        if fm.fileExists(atPath: work.path) {
            items.append(CleanItem(id: "work", title: "Build folder", path: work.path,
                detail: "The build's intermediate files. Without them a reinstall starts from scratch.", selected: true))
        }
        if let u = unityPath ?? unityApp?.path, fm.fileExists(atPath: u) {
            // the whole version folder Unity Hub (or this installer) made, else just Unity.app
            let dir = URL(fileURLWithPath: u).deletingLastPathComponent()
            let target = dir.lastPathComponent == unityVersion ? dir.path : u
            items.append(CleanItem(id: "unity", title: "Unity \(unityVersion)", path: target,
                detail: downloadedUnity ? "Downloaded by this installer; needed only to build the game."
                    : "Needed only to build the game. Keep it if you use this Unity version for anything else.",
                selected: downloadedUnity))
        }
        if let f = fmodFile, fm.fileExists(atPath: f.path) {
            items.append(CleanItem(id: "fmod", title: "FMOD Engine installer", path: f.path,
                detail: "The game has its own copy of FMOD. Needed again only to reinstall.", selected: false))
        }
        cleanItems = items
        for item in items { measure(item.id, item.path) }
    }

    func measure(_ id: String, _ path: String) {
        DispatchQueue.global().async {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/du")
            p.arguments = ["-sk", path]
            let pipe = Pipe()
            p.standardOutput = pipe
            p.standardError = FileHandle.nullDevice
            try? p.run()
            let d = pipe.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            let kb = Int64(String(decoding: d, as: UTF8.self).split(separator: "\t").first ?? "") ?? 0
            DispatchQueue.main.async { [weak self] in
                guard let self, let i = self.cleanItems.firstIndex(where: { $0.id == id }) else { return }
                self.cleanItems[i].size = kb * 1024
            }
        }
    }

    var selectedClean: [CleanItem] { cleanItems.filter { $0.selected && !$0.removed } }

    /// To the Trash, not deleted: everything can still be put back.
    func trashSelected() {
        for i in cleanItems.indices where cleanItems[i].selected && !cleanItems[i].removed {
            do {
                try fm.trashItem(at: URL(fileURLWithPath: cleanItems[i].path), resultingItemURL: nil)
                cleanItems[i].removed = true
                cleanItems[i].selected = false
                cleanItems[i].error = nil
            } catch {
                cleanItems[i].error = error.localizedDescription
            }
        }
    }

    func saveLog() {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "Syberia install log.txt"
        if panel.runModal() == .OK, let u = panel.url {
            try? log.joined(separator: "\n").write(to: u, atomically: true, encoding: .utf8)
        }
    }
}

// MARK: - views

struct Header: View {
    let title: String
    let subtitle: String
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.title2.weight(.semibold))
            Text(subtitle).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct WelcomePage: View {
    @EnvironmentObject var m: Installer
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Header(title: "Syberia – Remastered for Apple Silicon",
                   subtitle: "This installer builds a native Mac version of the game from your own copy of the GOG Windows release. The game's code is translated to arm64 and its shaders to Metal, on this Mac.")
            VStack(alignment: .leading, spacing: 10) {
                Label("Your GOG copy of Syberia – Remastered (the offline installer folder)", systemImage: "folder")
                Label("FMOD Engine 2.02.21 for Mac, free from fmod.com", systemImage: "speaker.wave.2")
                Label("Unity \(unityVersion), which the installer can download for you", systemImage: "cube")
                Label("About 40 GB of free space and 40 minutes", systemImage: "clock")
            }
            Text("The installer contains no game files. Nothing is sent anywhere: the game is built here and installed as an app in \(m.destination).")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            Spacer()
            HStack {
                Spacer()
                Button("Continue") { m.page = .requirements; m.runChecks() }
                    .keyboardShortcut(.defaultAction)
            }
        }
    }
}

struct RequirementsPage: View {
    @EnvironmentObject var m: Installer
    @State var askUnity = false

    let titles: [String: String] = [
        "toolchain": "Installer files", "chip": "Apple Silicon", "macos": "macOS 14 or later",
        "xcode": "Xcode command line tools", "python": "Python (included)",
        "unity": "Unity \(unityVersion) with Mac Build Support (IL2CPP)", "disk": "Free disk space",
    ]

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Header(title: "Requirements", subtitle: "The build uses Apple's compilers and Unity's own Mac player and IL2CPP runtime.")
            if m.checking && m.checks.isEmpty {
                ProgressView("Checking this Mac…").frame(maxWidth: .infinity)
            }
            VStack(alignment: .leading, spacing: 12) {
                ForEach(m.checks) { c in
                    HStack(alignment: .top, spacing: 10) {
                        Image(systemName: c.ok ? "checkmark.circle.fill" : "xmark.circle.fill")
                            .foregroundStyle(c.ok ? .green : .red)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(titles[c.id] ?? c.id).fontWeight(.medium)
                            Text(c.message).font(.callout).foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                            if !c.ok { actions(for: c.id) }
                        }
                    }
                }
            }
            Spacer()
            HStack {
                Button("Back") { m.page = .welcome }
                Spacer()
                Button("Check Again") { m.runChecks() }.disabled(m.checking || m.unityDownloading)
                Button("Continue") { m.page = .files }
                    .keyboardShortcut(.defaultAction)
                    .disabled(!m.allChecksOK || m.checking)
            }
        }
        .alert("Download Unity \(unityVersion)?", isPresented: $askUnity) {
            Button("Download") { m.downloadUnity() }
            Button("Unity Terms") { NSWorkspace.shared.open(unityTerms) }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("About 5 GB from Unity's servers (download.unity3d.com), 9 GB once unpacked into ~/Applications/Unity. Only its Mac player and IL2CPP are used. By downloading you accept the Unity Terms of Service.")
        }
    }

    @ViewBuilder func actions(for id: String) -> some View {
        switch id {
        case "xcode":
            HStack {
                Button("Install…") { m.installCommandLineTools() }
                Text("then Check Again").font(.callout).foregroundStyle(.secondary)
            }
        case "unity":
            if m.unityDownloading {
                VStack(alignment: .leading) {
                    ProgressView(value: m.unityProgress)
                    HStack {
                        Text(m.unityStatus).font(.callout).foregroundStyle(.secondary)
                        Spacer()
                        Button("Stop") { m.run?.process.terminate() }
                    }
                }
            } else {
                VStack(alignment: .leading, spacing: 4) {
                    HStack {
                        Button("Download Unity…") { askUnity = true }
                        Button("Choose Unity.app…") { m.chooseUnity() }
                    }
                    if !m.unityStatus.isEmpty {
                        Text(m.unityStatus).font(.callout).foregroundStyle(.secondary)
                    }
                }
            }
        default:
            EmptyView()
        }
    }
}

struct FilesPage: View {
    @EnvironmentObject var m: Installer

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Header(title: "Your files", subtitle: "Point the installer to your copy of the game and to FMOD for Mac. Neither is changed.")
            GroupBox {
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Text("Syberia – Remastered (GOG)").fontWeight(.medium)
                        Spacer()
                        Button("Choose…") { m.chooseGame() }
                    }
                    pathLine(m.gameFolder?.path ?? "The folder with setup_syberia_-_remastered_….exe and its .bin files, or an installed game")
                    switch m.gameKind(m.gameFolder) {
                    case .installer: status(true, "GOG offline installer found")
                    case .installed: status(true, "Installed game found")
                    case .none: if m.gameFolder != nil { status(false, "No GOG installer or installed game in this folder") }
                    }
                }.padding(6)
            }
            GroupBox {
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Text("FMOD Engine 2.02.21 for Mac").fontWeight(.medium)
                        Spacer()
                        Button("Download Page") { NSWorkspace.shared.open(fmodPage) }
                        Button("Choose…") { m.chooseFMOD() }
                    }
                    pathLine(m.fmodFile?.path ?? "The game's sound engine. Sign in at fmod.com, open FMOD Engine, older versions, 2.02.21, and download the Mac installer.")
                }.padding(6)
            }
            VStack(alignment: .leading, spacing: 6) {
                Text("The game will be installed in \(m.destination).").font(.callout)
                Toggle("Delete the build files when done (about 15 GB; a later reinstall starts from scratch)", isOn: $m.cleanAfter)
                    .font(.callout)
            }
            Spacer()
            HStack {
                Button("Back") { m.page = .requirements }
                Spacer()
                Button("Install") { m.install() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(!m.filesOK)
            }
        }
    }

    func pathLine(_ s: String) -> some View {
        Text(s).font(.callout).foregroundStyle(.secondary).lineLimit(2).truncationMode(.middle)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    func status(_ ok: Bool, _ s: String) -> some View {
        Label(s, systemImage: ok ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
            .font(.callout).foregroundStyle(ok ? .green : .orange)
    }
}

/// The build log: a text view with a scroll bar that is always shown, which
/// follows new lines while it is scrolled to the end.
struct LogView: NSViewRepresentable {
    let lines: [String]

    final class Coordinator {
        var shown = 0
        var first: String?
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> NSScrollView {
        let sv = NSTextView.scrollableTextView()
        sv.hasVerticalScroller = true
        sv.autohidesScrollers = false
        sv.scrollerStyle = .legacy
        sv.borderType = .lineBorder
        let tv = sv.documentView as! NSTextView
        tv.isEditable = false
        tv.isSelectable = true
        tv.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        tv.textColor = .textColor
        tv.textContainerInset = NSSize(width: 4, height: 4)
        return sv
    }

    func updateNSView(_ sv: NSScrollView, context: Context) {
        let tv = sv.documentView as! NSTextView
        let co = context.coordinator
        let atEnd = co.shown == 0 || sv.documentVisibleRect.maxY >= tv.bounds.height - 40
        let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.monospacedSystemFont(ofSize: 11, weight: .regular),
                                                    .foregroundColor: NSColor.textColor]
        if lines.first == co.first && lines.count >= co.shown {
            // only the new lines
            if lines.count == co.shown { return }
            let add = lines[co.shown...].map { $0 + "\n" }.joined()
            tv.textStorage?.append(NSAttributedString(string: add, attributes: attrs))
        } else {
            // the log was trimmed or replaced
            tv.textStorage?.setAttributedString(NSAttributedString(
                string: lines.map { $0 + "\n" }.joined(), attributes: attrs))
        }
        co.shown = lines.count
        co.first = lines.first
        if atEnd { tv.scrollToEndOfDocument(nil) }
    }
}

struct InstallingPage: View {
    @EnvironmentObject var m: Installer
    @State var showLog = true
    @State var askCancel = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Header(title: "Installing", subtitle: "This takes about 40 minutes and uses every core. You can keep using your Mac.")
            VStack(alignment: .leading, spacing: 6) {
                ProgressView(value: m.progress)
                HStack {
                    Text(m.step > 0 ? "Step \(m.step) of \(m.stages.count): \(m.stepTitle)" : m.stepTitle)
                    Spacer()
                    TimelineView(.periodic(from: .now, by: 1)) { t in
                        Text(elapsed(t.date)).monospacedDigit().foregroundStyle(.secondary)
                    }
                }.font(.callout)
            }
            // a fixed height: the log scrolls inside it and can't push the
            // progress off the window
            DisclosureGroup("Details", isExpanded: $showLog) { LogView(lines: m.log).frame(height: 290) }
            Spacer(minLength: 0)
            HStack {
                Spacer()
                Button(m.cancelling ? "Stopping…" : "Cancel") { askCancel = true }.disabled(m.cancelling)
            }
        }
        .confirmationDialog("Stop the installation?", isPresented: $askCancel) {
            Button("Stop", role: .destructive) { m.cancel() }
        } message: {
            Text("What is done so far is kept: installing again continues from the current step.")
        }
    }

    func elapsed(_ now: Date) -> String {
        let s = Int(now.timeIntervalSince(m.started))
        return String(format: "%d:%02d", s / 60, s % 60)
    }
}

struct DonePage: View {
    @EnvironmentObject var m: Installer
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Header(title: "Syberia is installed", subtitle: "The game is in \(m.appPath). It opens in fullscreen; press Command-Q to quit it.")
            Text("Your saves and settings are kept in \(launcherData.map { $0.path + "/home" } ?? "~/Library/Application Support/local.syberia-native.SyberiaHD").")
                .font(.callout).foregroundStyle(.secondary)
            if !m.cleanItems.isEmpty { CleanupBox() }
            Spacer()
            HStack {
                Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: m.appPath)]) }
                Spacer()
                Button("Quit") { NSApp.terminate(nil) }
                Button("Play") {
                    if launcherData != nil { runLauncherScript(["--play"]) }
                    NSWorkspace.shared.openApplication(at: URL(fileURLWithPath: m.appPath), configuration: .init())
                    NSApp.terminate(nil)
                }.keyboardShortcut(.defaultAction)
            }
        }
    }
}

func sizeText(_ n: Int64?) -> String {
    guard let n else { return "measuring…" }
    return ByteCountFormatter.string(fromByteCount: n, countStyle: .file)
}

struct CleanupBox: View {
    @EnvironmentObject var m: Installer
    @State var confirm = false

    var body: some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 10) {
                Text("No longer needed").fontWeight(.medium)
                ForEach($m.cleanItems) { $item in
                    HStack(alignment: .top, spacing: 8) {
                        Toggle("", isOn: $item.selected).labelsHidden().disabled(item.removed)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(item.removed ? "\(item.title): in the Trash" : "\(item.title) (\(sizeText(item.size)))")
                            Text(item.path).font(.caption).foregroundStyle(.secondary)
                                .lineLimit(1).truncationMode(.middle).textSelection(.enabled)
                            if let e = item.error {
                                Text(e).font(.caption).foregroundStyle(.orange)
                            } else if !item.removed {
                                Text(item.detail).font(.caption).foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                    }
                }
                HStack {
                    Text(m.cleanItems.contains(where: \.removed) ? "Empty the Trash to free the space." : "")
                        .font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Button("Move to Trash…") { confirm = true }.disabled(m.selectedClean.isEmpty)
                }
            }.padding(6)
        }
        .confirmationDialog("Move these to the Trash?", isPresented: $confirm) {
            Button("Move to Trash", role: .destructive) { m.trashSelected() }
        } message: {
            Text(m.selectedClean.map { "\($0.title) (\(sizeText($0.size)))\n\($0.path)" }.joined(separator: "\n\n"))
        }
    }
}

struct FailedPage: View {
    @EnvironmentObject var m: Installer
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Header(title: "The installation stopped", subtitle: "Fix the problem below and install again; finished steps are not repeated.")
            VStack(alignment: .leading, spacing: 6) {
                ForEach(Array(m.errors.suffix(5).enumerated()), id: \.offset) { _, e in
                    Label(e, systemImage: "exclamationmark.triangle.fill").foregroundStyle(.orange)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            if !m.log.isEmpty { LogView(lines: m.log).frame(height: 230) }
            Spacer(minLength: 0)
            HStack {
                Button("Save Log…") { m.saveLog() }.disabled(m.log.isEmpty)
                Spacer()
                Button("Back") { m.page = .files }.keyboardShortcut(.defaultAction)
            }
        }
    }
}

struct ContentView: View {
    @EnvironmentObject var m: Installer
    var body: some View {
        Group {
            switch m.page {
            case .welcome: WelcomePage()
            case .requirements: RequirementsPage()
            case .files: FilesPage()
            case .installing: InstallingPage()
            case .done: DonePage()
            case .failed: FailedPage()
            }
        }
        .padding(24)
        .frame(width: 680, height: 540)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var installer: Installer?
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    func applicationWillTerminate(_ notification: Notification) {
        MainActor.assumeIsolated { installer?.stopForQuit() }
    }
}

@main
enum Main {
    static func main() {
        let args = Array(CommandLine.arguments.dropFirst())
        if args.contains("--prepare") || args.contains("--play") { runLauncherScript(args) }
        // started by a launcher without them (its setup was skipped): the game once it is built
        if let d = launcherData, FileManager.default.fileExists(atPath: d.path + "/build/built") {
            runLauncherScript(["--play"] + args)
        }
        InstallerApp.main()
    }
}

struct InstallerApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
    @StateObject var installer = Installer()
    var body: some Scene {
        Window("Syberia Native", id: "main") {
            ContentView().environmentObject(installer)
                .onAppear { delegate.installer = installer }
        }
        .windowResizability(.contentSize)
    }
}
