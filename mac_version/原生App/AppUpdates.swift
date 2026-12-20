// 独立版专用。更新清单和安装包由 Sparkle 验签，本机后台只负责保护任务。
import Cocoa
import Sparkle

@MainActor
final class AppUpdates: NSObject, SPUUserDriver, SPUUpdaterDelegate {
    private weak var store: Store?
    private var updater: SPUUpdater?
    private var owner: String?
    private var timeout: Task<Void, Never>?
    private var result: String?
    private var expected: UInt64 = 0
    private var received: UInt64 = 0

    // 不在启动时构造更新器。所有用户偏好也只能触发手动检查。
    func check(from store: Store) {
        guard store.updateStatus == nil else { return }
        self.store = store
        if let owner {
            store.updateStatus = "正在恢复任务队列…"
            Task {
                if await release(owner, from: store) {
                    store.updateStatus = nil
                    check(from: store)
                } else { store.finishUpdate("无法恢复任务队列，请重新启动应用") }
            }
            return
        }
        result = nil
        store.updateStatus = "正在检查更新…"
        do {
            if updater == nil {
                let service = SPUUpdater(hostBundle: .main, applicationBundle: .main, userDriver: self, delegate: self)
                try service.start()
                updater = service
            }
            guard let updater, updater.canCheckForUpdates else {
                store.finishUpdate("请稍后再检查更新")
                return
            }
            updater.checkForUpdates()
        } catch {
            store.finishUpdate("更新服务未能启动")
        }
    }

    func updater(_ updater: SPUUpdater, mayPerform updateCheck: SPUUpdateCheck) throws {
        guard updateCheck == .updates else { throw CocoaError(.userCancelled) }
    }
    func updater(_ updater: SPUUpdater, shouldDownloadReleaseNotesForUpdate item: SUAppcastItem) -> Bool { false }
    func show(_ request: SPUUpdatePermissionRequest, reply: @escaping (SUUpdatePermissionResponse) -> Void) {
        reply(SUUpdatePermissionResponse(automaticUpdateChecks: false, sendSystemProfile: false))
    }

    func showUserInitiatedUpdateCheck(cancellation: @escaping () -> Void) {
        timeout?.cancel()
        timeout = Task { [weak self] in
            do { try await Task.sleep(nanoseconds: 15_000_000_000) } catch { return }
            self?.result = "检查更新超时，请稍后重试"
            cancellation()
        }
    }

    // 只展示签名清单内的纯文本，不打开外部页面或加载远程 HTML。
    private func confirm(_ item: SUAppcastItem) -> Bool {
        let current = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? ""
        let notes = item.itemDescription?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let alert = NSAlert()
        alert.messageText = "发现新版本 " + item.displayVersionString
        alert.informativeText = "当前版本 " + current + (notes.isEmpty ? "" : "\n\n" + String(notes.prefix(600)))
        alert.addButton(withTitle: "立即更新")
        alert.addButton(withTitle: "稍后").keyEquivalent = "\u{1b}"
        return alert.runModal() == .alertFirstButtonReturn
    }

    func showUpdateFound(with item: SUAppcastItem, state: SPUUserUpdateState,
                         reply: @escaping (SPUUserUpdateChoice) -> Void) {
        timeout?.cancel()
        guard state.userInitiated, item.installationType == "application",
              !item.isInformationOnlyUpdate, item.fileURL != nil, store != nil else {
            result = "更新包不可用，请稍后重试"
            reply(.dismiss)
            return
        }
        store?.updateStatus = "发现新版本 " + item.displayVersionString
        Task {
            guard confirm(item) else {
                // 已进入安装阶段时，dismiss 可能在退出时安装。此时明确取消。
                reply(state.stage == .installing ? .skip : .dismiss)
                return
            }
            owner = UUID().uuidString
            guard await reserve() else {
                reply(state.stage == .installing ? .skip : .dismiss)
                return
            }
            store?.updateStatus = "正在准备更新…"
            reply(.install)
        }
    }

    private func reserve() async -> Bool {
        guard let store, let owner else { return false }
        let response: Reply? = try? await store.api.post("app/update/reserve", ["owner": owner], timeout: 8)
        guard response?.ok == true else {
            result = response?.error?.msg ?? "无法确认任务状态，已暂缓更新"
            return false
        }
        return true
    }

    func showDownloadInitiated(cancellation: @escaping () -> Void) {
        expected = 0
        received = 0
        store?.updateStatus = "正在下载更新…"
    }
    func showDownloadDidReceiveExpectedContentLength(_ length: UInt64) { expected = length }
    func showDownloadDidReceiveData(ofLength length: UInt64) {
        received += length
        guard expected > 0 else { return }
        let text = "正在下载更新 \(Int(min(1, Double(received) / Double(expected)) * 100))%"
        if store?.updateStatus != text { store?.updateStatus = text }
    }
    func showDownloadDidStartExtractingUpdate() { store?.updateStatus = "正在校验并解压…" }
    func showExtractionReceivedProgress(_ progress: Double) {}
    func showUpdateReleaseNotes(with downloadData: SPUDownloadData) {}
    func showUpdateReleaseNotesFailedToDownloadWithError(_ error: Error) {}

    func showReady(toInstallAndRelaunch reply: @escaping (SPUUserUpdateChoice) -> Void) {
        Task {
            guard await reserve() else { reply(.skip); return }
            store?.updateStatus = "正在安装，即将重新启动…"
            reply(.install)
        }
    }
    func showInstallingUpdate(withApplicationTerminated terminated: Bool,
                              retryTerminatingApplication retry: @escaping () -> Void) {
        if !terminated { store?.updateStatus = "正在等待应用退出…" }
    }
    func showUpdateInstalledAndRelaunched(_ relaunched: Bool, acknowledgement: @escaping () -> Void) {
        acknowledgement()
    }
    func showUpdateNotFoundWithError(_ error: Error, acknowledgement: @escaping () -> Void) {
        timeout?.cancel()
        result = "已是最新版本"
        acknowledgement()
    }
    func showUpdaterError(_ error: Error, acknowledgement: @escaping () -> Void) {
        timeout?.cancel()
        if result == nil { result = owner == nil ? "无法检查更新，请稍后重试" : "更新失败，已保留原版本" }
        acknowledgement()
    }
    private func release(_ id: String, from store: Store) async -> Bool {
        for _ in 0..<2 {
            let response: Reply? = try? await store.api.post("app/update/release", ["owner": id], timeout: 5)
            if response?.ok == true {
                if owner == id { owner = nil }
                return true
            }
        }
        return false
    }

    func dismissUpdateInstallation() {
        timeout?.cancel()
        timeout = nil
        guard let store else { owner = nil; return }
        let message = result
        guard let owner else { store.finishUpdate(message); return }
        Task {
            let released = await release(owner, from: store)
            store.finishUpdate(released ? message : "任务队列尚未恢复，请再次刷新")
        }
    }
}
