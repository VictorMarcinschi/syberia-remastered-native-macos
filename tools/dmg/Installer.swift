// The app of the release (tools/dmg/make_release.sh), and what players start.
// The first time, its window asks for your GOG copy and FMOD for Mac and builds
// the game from them (tools/recomplauncher.py, which runs tools/install.sh). From
// then on it just starts the game. It holds no game files, only the toolchain:
// this repository's scripts, a Python and innoextract. For a launcher it does the
// same without a window, with --prepare and --play (recomplauncher.json).
import AppKit
import SwiftUI

let unityVersion = "2022.3.62f2"
let fmodPage = URL(string: "https://www.fmod.com/download")!
let unityTerms = URL(string: "https://unity.com/legal/terms-of-service")!

/// The folder a launcher gives the game for everything it writes.
let launcherData: URL? = ProcessInfo.processInfo.environment["RECOMPLAUNCHER_DATA"]
    .flatMap { $0.hasPrefix("/") ? URL(fileURLWithPath: $0) : nil }

/// Where the game is built.
let dataFolder = launcherData ?? FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Application Support/Syberia Native")
let gameApp = dataFolder.appendingPathComponent("SyberiaHD.app")

let packaged = (Bundle.main.resourceURL ?? Bundle.main.bundleURL).appendingPathComponent("toolchain")

/// The command line of tools/recomplauncher.py in a toolchain (nothing is written beside it).
func gameScript(_ args: [String], in tools: URL = packaged) -> [String] {
    [tools.appendingPathComponent("python/bin/python3").path, "-I", "-B",
     tools.appendingPathComponent("tools/recomplauncher.py").path] + args
}

/// Become the script.
func execGameScript(_ args: [String]) -> Never {
    let argv = gameScript(args)
    var c = argv.map { strdup($0) }
    c.append(nil)
    execv(argv[0], &c)
    FileHandle.standardError.write(Data("could not start \(argv[0]): \(String(cString: strerror(errno)))\n".utf8))
    exit(1)
}

enum GameStatus { case missing, update, ready }

/// Whether the game is built, and by build scripts that do what this version's do.
func gameStatus() -> GameStatus {
    func text(_ u: URL) -> String? {
        (try? String(contentsOf: u, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    guard let built = text(dataFolder.appendingPathComponent("build/built")),
          FileManager.default.isExecutableFile(atPath: gameApp.path + "/Contents/MacOS/SyberiaHD") else { return .missing }
    return built == text(packaged.appendingPathComponent("GAME_VERSION")) ? .ready : .update
}

/// Start the built game as Finder would: its own Dock icon, saves in ~/Library.
/// (Under a launcher, --play keeps everything in the launcher's folder.)
func startGame(_ args: [String]) -> Never {
    if launcherData != nil { execGameScript(["--play"] + args) }
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    p.arguments = [gameApp.path] + (args.isEmpty ? [] : ["--args"] + args)
    try? p.run()
    p.waitUntilExit()
    exit(p.terminationStatus)
}

// MARK: - model

struct Check: Identifiable {
    let id: String
    var ok: Bool
    var message: String
}

enum Page { case welcome, update, requirements, files, installing, done, failed }

/// Something the finished setup no longer needs, offered for the Trash.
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

/// Runs a command of the toolchain, line by line.
final class ScriptRun {
    let process = Process()
    private var buffer = Data()

    init(_ command: [String], env: [String: String], cwd: URL,
         line: @escaping (String) -> Void, exit: @escaping (Int32) -> Void) throws {
        process.executableURL = URL(fileURLWithPath: command[0])
        process.arguments = Array(command.dropFirst())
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
    @Published var log: [String] = []
    @Published var stepTitle = ""
    @Published var progress = 0.0
    @Published var started = Date()
    @Published var errors: [String] = []
    @Published var unityDownloading = false
    @Published var unityProgress = 0.0
    @Published var unityStatus = ""
    @Published var cancelling = false
    @Published var cleanItems: [CleanItem] = []
    var updating = false        // the game is there, built by an older version
    var lastLine = ""

    let fm = FileManager.default
    let work = dataFolder.appendingPathComponent("build")
    let unityCache = dataFolder.appendingPathComponent("cache/unity")   // deleted after the build
    var cachedUnity: URL { unityCache.appendingPathComponent("\(unityVersion)/Unity.app") }
    var toolchain: URL { work.appendingPathComponent("toolchain") }
    var run: ScriptRun?
    var activity: NSObjectProtocol?

    var allChecksOK: Bool { !checks.isEmpty && checks.allSatisfy(\.ok) }

    var env: [String: String] {
        var e: [String: String] = [:]
        if let u = unityApp { e["UNITY_EDITOR"] = u.path }
        return e
    }

    init() {
        if fm.fileExists(atPath: cachedUnity.path) { unityApp = cachedUnity }
        if Main.status == .update { updating = true; page = .update }
        let dl = fm.homeDirectoryForCurrentUser.appendingPathComponent("Downloads/fmodstudioapi20221mac-installer.dmg")
        if fm.fileExists(atPath: dl.path) { fmodFile = dl }
        // for working on the wizard: SYBERIA_INSTALLER_PREVIEW=installing|done shows
        // that page with made-up progress (nothing is run, built or removed);
        // =run sets the game up at once from SYBERIA_GAME and SYBERIA_FMOD
        switch ProcessInfo.processInfo.environment["SYBERIA_INSTALLER_PREVIEW"] {
        case "installing":
            stepTitle = "Translating the game code to arm64"; progress = 0.6
            log = (1...400).map { "preview log line \($0): clang -O2 -c fns_\($0).c" }
            page = .installing
        case "done":
            DispatchQueue.main.async { self.prepareCleanup(); self.page = .done }
        case "run":
            let e = ProcessInfo.processInfo.environment
            gameFolder = e["SYBERIA_GAME"].map { URL(fileURLWithPath: $0) }
            fmodFile = e["SYBERIA_FMOD"].map { URL(fileURLWithPath: $0) }
            DispatchQueue.main.async { self.install() }
        default: break
        }
    }

    /// The scripts run from a writable copy, without the download's quarantine.
    func prepareToolchain() throws {
        let src = packaged
        guard fm.fileExists(atPath: src.path) else {
            throw NSError(domain: "installer", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "The app is incomplete (no toolchain). Download it again."])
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

    func script(_ name: String, _ args: [String]) -> [String] {
        ["/bin/bash", toolchain.appendingPathComponent("tools/\(name)").path] + args
    }

    // MARK: requirements

    func runChecks() {
        checking = true
        do { try prepareToolchain() } catch {
            checks = [Check(id: "toolchain", ok: false, message: error.localizedDescription)]
            checking = false
            return
        }
        var found: [Check] = []
        run = try? ScriptRun(script("install.sh", ["--check", "--work", work.path]), env: env, cwd: work,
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
        let dest = cachedUnity.deletingLastPathComponent()
        try? fm.removeItem(at: dest)   // half unpacked by a run that was stopped; the downloads resume
        run = try? ScriptRun(script("get_unity.sh", ["--downloads", unityCache.path + "/downloads", "--dest", dest.path]), env: [:], cwd: work,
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
                if code == 0 { self.unityStatus = ""; self.unityApp = self.cachedUnity; self.runChecks() }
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
        var args = ["--prepare", "--data", dataFolder.path]
        if !updating {
            guard let game = gameFolder, let fmod = fmodFile else { return }
            args += ["--game=\(game.path)", "--fmod=\(fmod.path)"]
        }
        do { try prepareToolchain() } catch { fail([error.localizedDescription]); return }
        log = []
        errors = []
        lastLine = ""
        progress = 0
        stepTitle = "Starting"
        started = Date()
        cancelling = false
        page = .installing
        activity = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiated, .idleSystemSleepDisabled], reason: "Building the game")
        do {
            run = try ScriptRun(gameScript(args, in: toolchain), env: env, cwd: fm.temporaryDirectory,
                line: { [weak self] s in self?.handle(s) },
                exit: { [weak self] code in self?.finished(code) })
        } catch { fail([error.localizedDescription]) }
    }

    func handle(_ s: String) {
        if s.isEmpty { return }
        let parts = s.split(separator: " ", maxSplits: 2).map(String.init)
        if parts.count == 3, parts[0] == "progress", let f = Double(parts[1]) {
            progress = f
            stepTitle = parts[2]
            return
        }
        // the reason it stopped is the last line: "wrong-input game That is not…"
        let wrongFile = parts.count == 3 && parts[0] == "wrong-input"
        lastLine = wrongFile ? parts[2] : s
        if wrongFile { updating = false }   // the files have to be chosen again
        log.append(s)
        if log.count > 4000 { log.removeFirst(log.count - 3000) }
    }

    func finished(_ code: Int32) {
        run = nil
        if let a = activity { ProcessInfo.processInfo.endActivity(a); activity = nil }
        if code == 0 { prepareCleanup(); page = .done }
        else if cancelling { page = updating ? .update : .files }
        else { fail([lastLine.isEmpty ? "The build stopped (exit code \(code))." : lastLine]) }
    }

    /// Start the game and quit. Under a launcher this app stays, hidden, until the
    /// game is closed: the launcher follows the program it started.
    func play() {
        if launcherData == nil {
            NSWorkspace.shared.openApplication(at: gameApp, configuration: .init()) { _, _ in
                DispatchQueue.main.async { NSApp.terminate(nil) }
            }
            return
        }
        NSApp.hide(nil)
        run = try? ScriptRun(gameScript(["--play"]), env: [:], cwd: dataFolder, line: { _ in },
                             exit: { [weak self] _ in self?.run = nil; NSApp.terminate(nil) })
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
        // Unity found on this Mac (one this app downloaded is already gone)
        let home = fm.homeDirectoryForCurrentUser.path
        if let u = checks.first(where: { $0.id == "unity" && $0.ok })?.message,
           fm.fileExists(atPath: u + "/Unity.app"), !u.hasPrefix(dataFolder.path) {
            // the whole version folder Unity Hub made, else just Unity.app
            let target = URL(fileURLWithPath: u).lastPathComponent == unityVersion ? u : u + "/Unity.app"
            items.append(CleanItem(id: "unity", title: "Unity \(unityVersion)", path: target,
                detail: "Needed only to build the game. Keep it if you use this Unity version for anything else.",
                selected: false))
        }
        // versions up to 0.2 installed the game as an app of its own
        for old in ["/Applications/SyberiaHD.app", home + "/Applications/SyberiaHD.app"]
            where Bundle(path: old)?.bundleIdentifier == "local.syberia-native.SyberiaHD" {
            items.append(CleanItem(id: old, title: "The game from an older version", path: old,
                detail: "Installed by version 0.2 or earlier. This app replaces it; your saves are kept.", selected: false))
        }
        let oldBuild = home + "/Library/Application Support/SyberiaNative-install"
        if fm.fileExists(atPath: oldBuild) {
            items.append(CleanItem(id: "oldbuild", title: "Build folder of an older version", path: oldBuild,
                detail: "Left by version 0.2 or earlier; not used any more.", selected: false))
        }
        if let f = fmodFile, fm.fileExists(atPath: f.path) {
            items.append(CleanItem(id: "fmod", title: "FMOD Engine installer", path: f.path,
                detail: "The game has its own copy of FMOD.", selected: false))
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
        panel.nameFieldStringValue = "Syberia setup log.txt"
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
                   subtitle: "The first time, this app builds a native Mac version of the game from your own copy of the GOG Windows release. After that, opening it starts the game.")
            VStack(alignment: .leading, spacing: 10) {
                Label("Your GOG copy of Syberia – Remastered (the offline installer folder)", systemImage: "folder")
                Label("FMOD Engine 2.02.21 for Mac, free from fmod.com", systemImage: "speaker.wave.2")
                Label("Unity \(unityVersion), which can be downloaded for you", systemImage: "cube")
                Label("About 40 GB of free space and 40 to 60 minutes", systemImage: "clock")
            }
            Text("No game files are included, and nothing is sent anywhere: the game's code is translated to arm64 and its shaders to Metal on this Mac. It is kept in \(shortPath(dataFolder.path)).")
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

/// The game was built by an older version of the app.
struct UpdatePage: View {
    @EnvironmentObject var m: Installer
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Header(title: "Update the game", subtitle: "This version of Syberia Native builds the game differently. Updating takes 40 to 60 minutes and doesn't need your GOG copy or FMOD again. Your saves are kept.")
            Text("Unity \(unityVersion) is needed for it. If this Mac doesn't have it, the next page can download it again.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            Spacer()
            HStack {
                Button("Play Without Updating") { m.play() }
                Spacer()
                Button("Continue") { m.page = .requirements; m.runChecks() }.keyboardShortcut(.defaultAction)
            }
        }
    }
}

struct RequirementsPage: View {
    @EnvironmentObject var m: Installer
    @State var askUnity = false

    let titles: [String: String] = [
        "toolchain": "Build tools (included)", "chip": "Apple Silicon", "macos": "macOS 14 or later",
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
                Button("Back") { m.page = m.updating ? .update : .welcome }
                Spacer()
                Button("Check Again") { m.runChecks() }.disabled(m.checking || m.unityDownloading)
                Button(m.updating ? "Update" : "Continue") { if m.updating { m.install() } else { m.page = .files } }
                    .keyboardShortcut(.defaultAction)
                    .disabled(!m.allChecksOK || m.checking)
            }
        }
        .alert("Download Unity \(unityVersion)?", isPresented: $askUnity) {
            Button("Download") { m.downloadUnity() }
            Button("Unity Terms") { NSWorkspace.shared.open(unityTerms) }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("About 5 GB from Unity's servers (download.unity3d.com), 9 GB once unpacked. Only its Mac player and IL2CPP are used, and it is deleted after the build. By downloading you accept the Unity Terms of Service.")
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
            Header(title: "Your files", subtitle: "Choose your copy of the game and FMOD for Mac. Neither is changed.")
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
            Text("The game is kept in \(shortPath(dataFolder.path)), with the files a later version needs to update it without your GOG copy.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            Spacer()
            HStack {
                Button("Back") { m.page = .requirements }
                Spacer()
                Button("Set Up") { m.install() }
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
            Header(title: m.updating ? "Updating the game" : "Setting up the game", subtitle: "This takes 40 to 60 minutes and uses every core. You can keep using your Mac. The details can stay the same for 10 minutes or more in the longest steps.")
            VStack(alignment: .leading, spacing: 6) {
                ProgressView(value: m.progress)
                HStack {
                    Text(m.stepTitle)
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
        .confirmationDialog("Stop the setup?", isPresented: $askCancel) {
            Button("Stop", role: .destructive) { m.cancel() }
        } message: {
            Text("What is done so far is kept: starting again continues from the current step.")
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
            Header(title: "Syberia is ready", subtitle: "From now on, opening Syberia Native starts the game. It opens in fullscreen; press Command-Q to quit it.")
            Text("Your saves and settings are kept in \(launcherData.map { $0.path + "/home" } ?? "~/Library/Application Support/local.syberia-native.SyberiaHD").")
                .font(.callout).foregroundStyle(.secondary)
            if !m.cleanItems.isEmpty { CleanupBox() }
            Spacer()
            HStack {
                Spacer()
                Button("Quit") { NSApp.terminate(nil) }
                Button("Play") { m.play() }.keyboardShortcut(.defaultAction)
            }
        }
    }
}

func shortPath(_ s: String) -> String { (s as NSString).abbreviatingWithTildeInPath }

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
            Header(title: "The setup stopped", subtitle: "Fix the problem below and start again; finished steps are not repeated.")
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
                Button("Back") { m.page = m.updating ? .update : .files }.keyboardShortcut(.defaultAction)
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
            case .update: UpdatePage()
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
    static var status = GameStatus.missing
    static func main() {
        let args = Array(CommandLine.arguments.dropFirst())
        if args.contains("--prepare") || args.contains("--play") { execGameScript(args) }
        if ProcessInfo.processInfo.environment["SYBERIA_INSTALLER_PREVIEW"] == nil {
            status = gameStatus()
            // set up: this is the game. (A launcher runs --prepare for updates itself.)
            if status == .ready || (status == .update && launcherData != nil) { startGame(args) }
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
