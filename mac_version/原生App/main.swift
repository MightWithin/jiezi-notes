// 芥子听课 · 原生窗口
//
// 这个 App 做三件事：启动同一文件夹里的 app.py（界面背后的程序）；用 SwiftUI 显示主页、下载回放、
// 设置三页（Store.swift、Views.swift）；看板书、时间轴、转写稿、框选位置这四个以看图为主的页面
// 仍用 app.py 提供的网页，直接显示在这个窗口里（Views.swift 的 WebPane）。截板书、转写、下载回放仍由 Python 程序完成。
// 用「构建App.command」编译；不需要 Xcode，只要装了 Command Line Tools。

import Cocoa
import SwiftUI
import WebKit

/// 启动中 / 启动不了时显示的一页
struct LaunchView: View {
    var message: String; var detail: String
    var retry: (() -> Void)? = nil
    var body: some View {
        // 在窗口正中间。只有一句话时（正在启动）和其他“正在读取”的提示一个样子：转圈加一行字；
        // 启动不了时上面是一句标题，下面是说明。
        VStack(spacing: 10) {
            if detail.isEmpty {
                ProgressView().controlSize(.small).padding(.bottom, 2)
                Text(message).font(.system(size: 14)).foregroundStyle(Color.ink2)
            } else {
                Text(message).font(.system(size: 20, weight: .bold))
                Text(detail).font(.system(size: 14)).foregroundStyle(Color.ink2).lineSpacing(5).textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true).frame(maxWidth: 600)
            }
            if let retry { Button("重新启动", action: retry).buttonStyle(Pill(kind: .primary)).padding(.top, 12) }
        }
        .multilineTextAlignment(.center).padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity).padding(.bottom, 40)
        .background(Color.bg).foregroundStyle(Color.ink)
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    var window: NSWindow!
    var server: Process?
    var store: Store?
    var output = ""
    var loaded = false
    let replayBridgeToken = UUID().uuidString
    var quitting = false
    #if JIEZI_SPARKLE
    private let updates = AppUpdates()
    #endif
    /// 程序文件在哪。两种用法：
    /// - 独立 App：脚本在 App 里面的 Resources/tool；
    /// - 开发时的用法：App 和 app.py 放在同一个文件夹里。
    static let bundledTool: URL? = {
        guard let r = Bundle.main.resourceURL?.appendingPathComponent("tool"),
              FileManager.default.fileExists(atPath: r.appendingPathComponent("app.py").path) else { return nil }
        return r
    }()
    static var standalone: Bool { bundledTool != nil }
    let toolDir = AppDelegate.bundledTool ?? Bundle.main.bundleURL.deletingLastPathComponent()
    static let minSize = NSSize(width: 1080, height: 700)          // 窗口最小尺寸

    // MARK: 启动

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 840),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.title = "芥子听课"
        // 标题栏和内容连成一片：名字放在红绿灯右边，三个图标放在最右边（都是标题栏自己的部件，所以空白处照常能拖动窗口）
        window.titlebarAppearsTransparent = true; window.titleVisibility = .hidden
        window.backgroundColor = NSColor(Color.bg)
        let bar = NSToolbar(identifier: "main"); bar.showsBaselineSeparator = false
        window.toolbar = bar; window.toolbarStyle = .unified
        addAccessory(TitleLabel(), .leading)
        applyIcon(Theme.current.id)
        if let look = UserDefaults.standard.string(forKey: "testAppearance") {          // 只给测试用：强制浅色 / 深色
            NSApp.appearance = NSAppearance(named: look == "light" ? .aqua : .darkAqua)
        }
        window.minSize = AppDelegate.minSize
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.center()
        window.setFrameAutosaveName("CourseNotesMain")
        show(message: "正在启动…", detail: "")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        startServer()
    }

    /// 图标跟着主题色走：每种主题有一张画好的图标（Resources/icon_<主题>.png）。
    /// 只更新程序坞中的运行图标，保持已签名的 App 包不变。
    func applyIcon(_ theme: String) {
        guard let url = Bundle.main.url(forResource: "icon_" + theme, withExtension: "png"), let image = NSImage(contentsOf: url) else { return }
        NSApp.applicationIconImage = image
    }

    func addAccessory<V: View>(_ view: V, _ side: NSLayoutConstraint.Attribute) {
        let host = NSHostingView(rootView: view)
        host.frame.size = host.fittingSize
        let c = NSTitlebarAccessoryViewController(); c.view = host; c.layoutAttribute = side
        window.addTitlebarAccessoryViewController(c)
    }

    /// 换窗口里显示的内容。SwiftUI 的内容视图默认会按自己的内容去改窗口的尺寸限制，把最小尺寸盖掉，
    /// 所以这里把那个自动行为关掉，并且每次都重新设一遍最小尺寸；窗口比最小尺寸小就撑大。
    func setContent<V: View>(_ view: V) {
        let host = NSHostingView(rootView: view)
        host.sizingOptions = []
        window.contentView = host
        window.minSize = AppDelegate.minSize
        var f = window.frame
        if f.width < AppDelegate.minSize.width || f.height < AppDelegate.minSize.height {
            let h = max(f.height, AppDelegate.minSize.height)
            f.origin.y -= h - f.height; f.size = NSSize(width: max(f.width, AppDelegate.minSize.width), height: h)
            window.setFrame(f, display: true)
        }
    }
    func windowWillResize(_ sender: NSWindow, to frameSize: NSSize) -> NSSize {          // 再保一道：拖动时不让它小于最小尺寸
        NSSize(width: max(frameSize.width, AppDelegate.minSize.width), height: max(frameSize.height, AppDelegate.minSize.height))
    }

    func show(message: String, detail: String) {
        setContent(LaunchView(message: message, detail: detail))
    }

    /// 能用的 Python 和 PATH：由「构建App.command」写在 启动环境.json 里。
    func launchEnvironment() -> (python: String, path: String)? {
        let file = toolDir.appendingPathComponent("启动环境.json")
        guard let data = try? Data(contentsOf: file),
              let object = try? JSONSerialization.jsonObject(with: data),
              let dict = object as? [String: Any],
              let python = dict["python"] as? String,
              FileManager.default.isExecutableFile(atPath: python) else { return nil }
        return (python, (dict["path"] as? String) ?? "")
    }

    /// 独立 App：在本机找一个 3.9 以上的 Python，优先用已装好 opencv 的。找到的记下来，下次直接用。
    /// 不直接运行 /usr/bin/python3：没装命令行工具时它只会弹出安装提示。
    nonisolated static func findPython() -> String? {
        let fm = FileManager.default, home = fm.homeDirectoryForCurrentUser.path
        func works(_ python: String, _ code: String) -> Bool {
            guard fm.isExecutableFile(atPath: python) else { return false }
            let p = Process(); p.executableURL = URL(fileURLWithPath: python); p.arguments = ["-c", code]
            p.standardOutput = FileHandle.nullDevice; p.standardError = FileHandle.nullDevice; p.standardInput = FileHandle.nullDevice
            do { try p.run() } catch { return false }
            p.waitUntilExit(); return p.terminationStatus == 0
        }
        let version = "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"
        if let saved = UserDefaults.standard.string(forKey: "pythonPath"), works(saved, version) { return saved }
        var candidates = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
                          home + "/miniforge3/bin/python3", home + "/miniconda3/bin/python3", home + "/anaconda3/bin/python3", "/opt/homebrew/Caskroom/miniforge/base/bin/python3",
                          "/Library/Developer/CommandLineTools/usr/bin/python3", "/Applications/Xcode.app/Contents/Developer/usr/bin/python3"]
        if let custom = ProcessInfo.processInfo.environment["NOTES_PYTHON"] { candidates.insert(custom, at: 0) }
        let usable = candidates.filter { works($0, version) }
        let chosen = usable.first { works($0, "import cv2, numpy") } ?? usable.first
        if let chosen { UserDefaults.standard.set(chosen, forKey: "pythonPath") }
        return chosen
    }

    func startServer() {
        guard FileManager.default.fileExists(atPath: toolDir.appendingPathComponent("app.py").path) else {
            show(message: "未找到程序文件", detail: "「芥子听课.app」需与 app.py 位于同一文件夹中。\n请勿将 App 单独移至他处；如需放入程序坞，直接拖入即可。")
            return
        }
        if AppDelegate.standalone {                      // 找 Python 可能要一两秒（头一次）：放到后台，窗口先显示“正在启动…”
            DispatchQueue.global(qos: .userInitiated).async {
                let python = AppDelegate.findPython()
                DispatchQueue.main.async { [weak self] in
                    guard let self else { return }
                    guard let python else {
                        self.show(message: "未找到 Python", detail: "本应用需要 Python 3.9 或更高版本。\n\n请打开“终端”，运行 xcode-select --install 安装 Apple 的命令行工具（其中包含 Python），\n或从 python.org 下载安装，然后重新打开本应用。")
                        return
                    }
                    self.launch(python: python, path: "/opt/homebrew/bin:/usr/local/bin")
                }
            }
            return
        }
        guard let env = launchEnvironment() else {
            show(message: "尚未完成初始化", detail: "未找到可用的 Python 环境记录。\n请运行同一文件夹中的「构建App.command」一次，然后重新打开本 App。")
            return
        }
        launch(python: env.python, path: env.path)
    }

    func launch(python: String, path: String) {
        let env = (python: python, path: path)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: env.python)
        process.arguments = ["-u", toolDir.appendingPathComponent("app.py").path]
        process.currentDirectoryURL = toolDir
        var environment = ProcessInfo.processInfo.environment
        let basePath = environment["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        environment["PATH"] = [env.path, "/opt/homebrew/bin", "/usr/local/bin", basePath].filter { !$0.isEmpty }.joined(separator: ":")
        environment["NOTES_NO_WINDOW"] = "1"
        environment["NOTES_PORTS"] = ProcessInfo.processInfo.environment["NOTES_PORTS"] ?? "8787,8788,8789,0"
        environment["NOTES_REPLAY_BRIDGE_TOKEN"] = replayBridgeToken
        environment["NOTES_APP_EXECUTABLE"] = Bundle.main.executableURL?.path ?? ""
        environment["NOTES_PARENT"] = String(ProcessInfo.processInfo.processIdentifier)
        environment["PYTHONIOENCODING"] = "utf-8"
        if AppDelegate.standalone {
            environment["NOTES_STANDALONE"] = "1"     // app_paths.py 分别定位独立版设置和登录目录，兼容改名前的数据
            environment["PYTHONPYCACHEPREFIX"] = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Caches/芥子听课/pycache").path   // 不往 App 里写 __pycache__
        }
        process.environment = environment

        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        process.standardInput = FileHandle.nullDevice
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty { handle.readabilityHandler = nil; return }
            let text = String(data: data, encoding: .utf8) ?? ""
            DispatchQueue.main.async { self?.received(text) }
        }
        process.terminationHandler = { [weak self] finished in
            let status = finished.terminationStatus
            DispatchQueue.main.async { self?.serverEnded(status: status) }
        }
        do {
            try process.run()
            server = process
        } catch {
            show(message: "无法启动", detail: "运行 Python 失败：\(error.localizedDescription)\n\n" + (AppDelegate.standalone ? "请重新打开本应用。" : "请重新运行「构建App.command」。"))
            UserDefaults.standard.removeObject(forKey: "pythonPath")
        }
    }

    func received(_ text: String) {
        output += text
        if output.count > 20000 { output = String(output.suffix(10000)) }
        if !loaded, let range = output.range(of: "http://127\\.0\\.0\\.1:[0-9]+/", options: .regularExpression),
           let url = URL(string: String(output[range])) {
            loaded = true
            let s = Store(base: url, toolDir: toolDir, replayToken: replayBridgeToken)
            #if JIEZI_SPARKLE
            if Self.standalone {
                s.checkForUpdate = { [weak self, weak s] in
                    if let s { self?.updates.check(from: s) }
                }
            }
            #endif
            s.onTheme = { [weak self] id in self?.applyIcon(id) }
            store = s
            if CommandLine.arguments.contains("--download") { s.page = .download; Task { await s.loadCourses() } }
            setContent(RootView(store: s))        // 内容自动排在标题栏（红绿灯）下面
            addAccessory(TopIcons(store: s), .trailing)
        }
    }

    func serverEnded(status: Int32) {
        server = nil
        if quitting { return }
        loaded = false; store?.shutdown(); store = nil
        let failed = output.split(separator: "\n").suffix(8).joined(separator: "\n")
        setContent(LaunchView(message: "后台程序已停止", detail: "后台程序已退出（代码 \(status)）。可重新启动，已保存的登录状态不受影响。\n\n" + failed, retry: { [weak self] in
            guard let self else { return }
            self.output = ""; self.show(message: "正在重新启动…", detail: ""); self.startServer()
        }))
        for (i, c) in window.titlebarAccessoryViewControllers.enumerated().reversed() where c.layoutAttribute == .trailing { window.removeTitlebarAccessoryViewController(at: i) }
    }

    // MARK: 退出

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { return false }

    func windowShouldClose(_ sender: NSWindow) -> Bool {          // 关主窗口 = 退出（会先问还有没有任务）
        NSApp.terminate(nil); return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard loaded, server != nil, let count = store?.jobs.filter(\.live).count, count > 0 else { return .terminateNow }
        let alert = NSAlert()
        alert.messageText = "仍有 \(count) 个任务未完成"
        alert.informativeText = "退出将中断进行中的关键帧截取和回放下载（下载进度会保留，可在下次继续）。已提交至云端的语音转录不受影响。"
        alert.addButton(withTitle: "退出")
        alert.addButton(withTitle: "取消")
        return alert.runModal() == .alertFirstButtonReturn ? .terminateNow : .terminateCancel
    }

    func applicationWillTerminate(_ notification: Notification) {
        quitting = true; store?.shutdown()
        if let process = server, process.isRunning { process.terminate() }
    }

    // MARK: 菜单（有了“编辑”菜单，输入框里才能用 ⌘C ⌘V ⌘A）

    func buildMenu() {
        let main = NSMenu()

        let appItem = NSMenuItem(); main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "隐藏芥子听课", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "退出芥子听课", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem(); main.addItem(editItem)
        let edit = NSMenu(title: "编辑")
        edit.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = edit.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        edit.addItem(NSMenuItem.separator())
        edit.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit

        let windowItem = NSMenuItem(); main.addItem(windowItem)
        let windowMenu = NSMenu(title: "窗口")
        windowMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "关闭", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        windowItem.submenu = windowMenu
        NSApp.windowsMenu = windowMenu

        NSApp.mainMenu = main
    }
}

MainActor.assumeIsolated {
    let app = NSApplication.shared
    let delegate: NSApplicationDelegate
    if (CommandLine.arguments.contains("--teaching-login") || CommandLine.arguments.contains("--replay-login") || CommandLine.arguments.contains("--teaching-logout")) {
        let input = FileHandle.standardInput.readDataToEndOfFile()
        guard let obj = try? JSONSerialization.jsonObject(with: input) as? [String: String],
              let raw = obj["base"], let base = URL(string: raw), base.scheme == "http",
              ["127.0.0.1", "localhost"].contains(base.host ?? ""), base.port != nil,
              let token = obj["token"], !token.isEmpty else { exit(2) }
        delegate = TeachingLoginDelegate(api: API(base: base, replayToken: token), clearOnly: CommandLine.arguments.contains("--teaching-logout"), source: ReplayLoginSource(rawValue: obj["source"] ?? "teaching") ?? .teaching)
    } else { delegate = AppDelegate() }
    app.delegate = delegate
    app.setActivationPolicy(.regular)
    app.run()
}
