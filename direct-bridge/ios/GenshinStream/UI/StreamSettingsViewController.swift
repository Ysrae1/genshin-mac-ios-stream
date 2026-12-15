import UIKit

/// Content hosted inside the floating control's single native glass surface.
final class StreamSettingsViewController: UIViewController {
    var onFillChange: ((Bool) -> Void)?
    var showsStats = false
    var onStatsChange: ((Bool) -> Void)?
    var onContinue: (() -> Void)?
    var onDisconnect: (() -> Void)?
    var onRecordingToggle: (() -> Void)?
    var onBitrateSelection: ((Int) -> Void)?
    var onCodecSelection: ((String) -> Void)?
    var onExposureChange: ((Int) -> Void)?
    var onExposureLock: (() -> Void)?
    var onExposureRoute: ((Bool) -> Void)?
    private let route: UIButton = {
        var style: UIButton.Configuration
        if #available(iOS 26.0, macCatalyst 26.0, *) {
            style = .glass()
        } else {
            style = .tinted()
            style.baseBackgroundColor = .white
        }
        style.buttonSize = .small
        style.cornerStyle = .capsule
        style.baseForegroundColor = .label
        style.contentInsets = .init(top: 3, leading: 10, bottom: 3, trailing: 10)
        style.image = UIImage(systemName: "chevron.down", withConfiguration:
            UIImage.SymbolConfiguration(pointSize: 10, weight: .semibold))
        style.imagePlacement = .trailing
        style.imagePadding = 5
        style.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { input in
            var output = input
            output.font = .systemFont(ofSize: 13, weight: .semibold)
            return output
        }
        return UIButton(configuration: style)
    }()
    private let exposureLock = UIButton(type: .system)
    private let exposureStack = UIStackView()
    private let exposureSlider = UISlider()
    private let exposureValue = UILabel()
    private let exposureReset = UIButton(type: .system)
    private var displayedExposure: Int?
    private let codec = UIButton(type: .system)
    private let scroll = UIScrollView()
    private let info = UIButton(type: .system)
    var profileProvider: (() -> String)?
    private let statusText: String
    private let routeTitle: String
    private let fillsScreen: Bool
    private let canFillScreen: Bool
    private let profileText: String
    private let heading = UILabel()
    private let back = UIButton(type: .system)
    private let mainStack = UIStackView()
    private let bitrate = UIButton(type: .system)
    private let record = UIButton(type: .system)
    private let actions = UIStackView()
    private lazy var exitButton = action("断开串流", image: "power") { [weak self] in self?.onDisconnect?() }
    private lazy var exitWidth = exitButton.widthAnchor.constraint(equalToConstant: 48)
    private var clock: Timer?
    private let detailsStack = UIStackView()
    private let details = UITextView()

    init(statusText: String, routeTitle: String, fullBleed: Bool, canFillScreen: Bool, profileText: String) {
        self.statusText = statusText; self.routeTitle = routeTitle
        self.fillsScreen = fullBleed; self.canFillScreen = canFillScreen; self.profileText = profileText
        super.init(nibName: nil, bundle: nil)
        preferredContentSize = VideoGeometry.settingsSize
        exposureStack.isHidden = true
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override func viewDidLoad() {
        super.viewDidLoad()
        overrideUserInterfaceStyle = .dark
        view.backgroundColor = .clear; view.tintColor = StreamTheme.accent
        let header = UIView(); header.translatesAutoresizingMaskIntoConstraints = false
        heading.text = "串流设置"; heading.font = .systemFont(ofSize: 17, weight: .semibold)
        heading.textAlignment = .center; heading.translatesAutoresizingMaskIntoConstraints = false
        let summary = UILabel(); summary.numberOfLines = 1; summary.font = .systemFont(ofSize: 12)
        summary.textColor = .secondaryLabel; summary.textAlignment = .center
        summary.text = "\(statusText) · \(routeTitle)"
        [heading, summary].forEach { $0.setContentHuggingPriority(.required, for: .vertical) }
        let titleStack = UIStackView(arrangedSubviews: [heading, summary])
        titleStack.axis = .vertical; titleStack.alignment = .center; titleStack.spacing = 4
        titleStack.translatesAutoresizingMaskIntoConstraints = false
        back.setImage(UIImage(systemName: "chevron.left"), for: .normal)
        back.accessibilityLabel = "返回串流设置"; back.isHidden = true
        back.addAction(UIAction { [weak self] _ in self?.showDetails(false) }, for: .touchUpInside)
        back.translatesAutoresizingMaskIntoConstraints = false; header.addSubview(back)
        header.addSubview(titleStack); view.addSubview(header)
        info.setImage(UIImage(systemName: "info.circle"), for: .normal)
        info.accessibilityLabel = "画布信息"
        info.addAction(UIAction { [weak self] _ in self?.showDetails(true) }, for: .touchUpInside)
        let close = UIButton(type: .system)
        close.setImage(UIImage(systemName: "xmark.circle.fill"), for: .normal)
        close.tintColor = .secondaryLabel
        close.accessibilityLabel = "返回游戏"
        close.addAction(UIAction { [weak self] _ in self?.onContinue?() }, for: .touchUpInside)
        for button in [info, close] {
            button.translatesAutoresizingMaskIntoConstraints = false
            header.addSubview(button)
            NSLayoutConstraint.activate([
                button.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                button.widthAnchor.constraint(equalToConstant: 44), button.heightAnchor.constraint(equalToConstant: 44)
            ])
        }
        NSLayoutConstraint.activate([
            info.leadingAnchor.constraint(equalTo: header.leadingAnchor),
            close.trailingAnchor.constraint(equalTo: header.trailingAnchor),
            header.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor, constant: 12),
            header.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -12),
            header.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor, constant: 4),
            header.heightAnchor.constraint(equalToConstant: 44),
            titleStack.centerXAnchor.constraint(equalTo: header.centerXAnchor),
            titleStack.centerYAnchor.constraint(equalTo: header.centerYAnchor),
            titleStack.leadingAnchor.constraint(greaterThanOrEqualTo: header.leadingAnchor, constant: 44),
            titleStack.trailingAnchor.constraint(lessThanOrEqualTo: header.trailingAnchor, constant: -44),
            back.leadingAnchor.constraint(equalTo: header.leadingAnchor),
            back.centerYAnchor.constraint(equalTo: header.centerYAnchor),
            back.widthAnchor.constraint(equalToConstant: 44), back.heightAnchor.constraint(equalToConstant: 44)
        ])
        let fillTitle = UILabel(); fillTitle.text = "铺满画面"; fillTitle.font = .systemFont(ofSize: 15)
        let fillSwitch = UISwitch(); fillSwitch.isOn = fillsScreen && canFillScreen
        fillSwitch.isEnabled = canFillScreen; fillSwitch.onTintColor = StreamTheme.accent
        fillSwitch.accessibilityLabel = "铺满画面"
        fillSwitch.addAction(UIAction { [weak self, weak fillSwitch] _ in
            guard let self, self.canFillScreen, let fillSwitch else { return }
            self.onFillChange?(fillSwitch.isOn)
        }, for: .valueChanged)
        let fillRow = UIView()
        fillSwitch.accessibilityHint = canFillScreen ? "关闭后保留对称边距" : "画布比例不匹配，完整显示画面"
        if !canFillScreen { fillTitle.text = "铺满画面（不可用）"; fillTitle.textColor = .secondaryLabel }
        [fillTitle, fillSwitch].forEach { $0.translatesAutoresizingMaskIntoConstraints = false; fillRow.addSubview($0) }
        NSLayoutConstraint.activate([
            fillTitle.leadingAnchor.constraint(equalTo: fillRow.leadingAnchor),
            fillTitle.centerYAnchor.constraint(equalTo: fillRow.centerYAnchor),
            fillSwitch.trailingAnchor.constraint(equalTo: fillRow.trailingAnchor),
            fillSwitch.centerYAnchor.constraint(equalTo: fillRow.centerYAnchor)
        ])
        let statsSwitch = UISwitch()
        statsSwitch.isOn = showsStats
        statsSwitch.onTintColor = StreamTheme.accent
        statsSwitch.accessibilityLabel = "实时串流统计"
        statsSwitch.addAction(UIAction { [weak self, weak statsSwitch] _ in
            guard let statsSwitch else { return }
            self?.onStatsChange?(statsSwitch.isOn)
        }, for: .valueChanged)
        let statsTitle = UILabel()
        statsTitle.text = statsSwitch.accessibilityLabel
        statsTitle.font = fillTitle.font
        let statsRow = UIStackView(arrangedSubviews: [statsTitle, statsSwitch])
        statsRow.alignment = .center
        statsRow.distribution = .equalSpacing
        for (button, name) in [(codec, "视频编码"), (bitrate, "视频码率")] {
            let title = UILabel()
            title.text = name
            title.font = fillTitle.font
            title.isAccessibilityElement = false
            title.translatesAutoresizingMaskIntoConstraints = false
            button.addSubview(title)
            button.accessibilityLabel = name
            button.contentHorizontalAlignment = .trailing
            button.showsMenuAsPrimaryAction = true
            NSLayoutConstraint.activate([
                title.leadingAnchor.constraint(equalTo: button.leadingAnchor),
                title.centerYAnchor.constraint(equalTo: button.centerYAnchor)
            ])
        }
        record.addAction(UIAction { [weak self] _ in self?.onRecordingToggle?() }, for: .touchUpInside)
        let exit = exitButton
        exit.accessibilityLabel = "断开串流"
        exit.configuration?.baseForegroundColor = .systemRed
        actions.addArrangedSubview(record)
        actions.addArrangedSubview(exit)
        record.titleLabel?.adjustsFontSizeToFitWidth = true
        record.titleLabel?.minimumScaleFactor = 0.8
        let divider = UIView()
        divider.backgroundColor = .separator
        divider.heightAnchor.constraint(equalToConstant: 1).isActive = true
        buildExposure()
        [codec, bitrate, exposureStack, fillRow, statsRow, divider, actions].forEach { mainStack.addArrangedSubview($0) }
        mainStack.axis = .vertical
        mainStack.setCustomSpacing(6, after: statsRow)
        mainStack.setCustomSpacing(10, after: divider)
        [codec, bitrate, fillRow, statsRow, record, exit].forEach { $0.heightAnchor.constraint(equalToConstant: 44).isActive = true }
        details.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
        details.isEditable = false; details.isSelectable = true; details.backgroundColor = .clear
        detailsStack.addArrangedSubview(details)
        detailsStack.axis = .vertical; detailsStack.spacing = 8; detailsStack.isHidden = true
        let contentInset: CGFloat = 18
        scroll.contentInsetAdjustmentBehavior = .never
        scroll.addSubview(mainStack)
        mainStack.translatesAutoresizingMaskIntoConstraints = false
        for content in [scroll, detailsStack] {
            // Keep the switch thumb and its shadow inside the scroll view's clip.
            let sideInset: CGFloat = content === scroll ? 0 : contentInset
            content.translatesAutoresizingMaskIntoConstraints = false; view.addSubview(content)
            NSLayoutConstraint.activate([
                content.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor, constant: sideInset),
                content.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -sideInset),
                content.topAnchor.constraint(equalTo: header.bottomAnchor, constant: 4)
            ])
        }
        NSLayoutConstraint.activate([
            scroll.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -12),
            mainStack.leadingAnchor.constraint(equalTo: scroll.contentLayoutGuide.leadingAnchor, constant: contentInset),
            mainStack.trailingAnchor.constraint(equalTo: scroll.contentLayoutGuide.trailingAnchor, constant: -contentInset),
            mainStack.topAnchor.constraint(equalTo: scroll.contentLayoutGuide.topAnchor),
            mainStack.bottomAnchor.constraint(equalTo: scroll.contentLayoutGuide.bottomAnchor),
            mainStack.widthAnchor.constraint(equalTo: scroll.frameLayoutGuide.widthAnchor, constant: -2 * contentInset)
        ])
        detailsStack.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -contentInset).isActive = true
    }
    private func buildExposure() {
        let title = UILabel()
        title.text = "HDR 曝光补偿"
        title.font = .systemFont(ofSize: 15)
        exposureValue.font = .monospacedDigitSystemFont(ofSize: 15, weight: .medium)
        exposureValue.textAlignment = .right
        route.showsMenuAsPrimaryAction = true
        route.widthAnchor.constraint(equalToConstant: 72).isActive = true
        route.heightAnchor.constraint(equalToConstant: 28).isActive = true
        title.setContentHuggingPriority(.required, for: .horizontal)
        let labels = UIStackView(arrangedSubviews: [title, route, exposureValue])
        labels.alignment = .center
        labels.spacing = 8
        exposureReset.setImage(UIImage(systemName: "arrow.counterclockwise"), for: .normal)
        exposureReset.accessibilityLabel = "曝光恢复至 0 EV"
        exposureReset.addAction(UIAction { [weak self] _ in self?.selectExposure(0) }, for: .touchUpInside)
        exposureSlider.minimumValue = -12
        exposureSlider.maximumValue = 6
        exposureSlider.isContinuous = true
        exposureSlider.accessibilityLabel = title.text
        exposureSlider.accessibilityHint = "向左降低串流亮度，向右提高。0 EV 保留原始画面。"
        exposureSlider.addAction(UIAction { [weak self] _ in
            guard let self else { return }
        // Six steps per EV, including −1 and −1⅓.
            let step = self.exposureSlider.value.rounded()
            self.selectExposure(Int((step * 100 / 6).rounded()))
        }, for: .valueChanged)
        exposureSlider.addAction(UIAction { [weak self] _ in
            guard let self, let value = self.displayedExposure else { return }
            self.exposureSlider.value = Float(value) * 6 / 100
        }, for: [.touchUpInside, .touchUpOutside, .touchCancel])
        exposureLock.addAction(UIAction { [weak self] _ in self?.onExposureLock?() }, for: .touchUpInside)
        let controls = UIStackView(arrangedSubviews: [exposureSlider, exposureReset, exposureLock])
        controls.setCustomSpacing(8, after: exposureSlider)
        exposureLock.widthAnchor.constraint(equalToConstant: 44).isActive = true
        exposureReset.widthAnchor.constraint(equalToConstant: 44).isActive = true
        exposureStack.axis = .vertical
        exposureStack.addArrangedSubview(labels)
        exposureStack.addArrangedSubview(controls)
        let height = controls.heightAnchor.constraint(equalToConstant: 44)
        height.priority = .defaultHigh
        height.isActive = true
    }
    private func showExposure(_ value: Int) {
        displayedExposure = value
        let label = value == 0 ? "0 EV" : String(format: "%+.2f EV", Double(value) / 100)
        exposureValue.text = label
        exposureSlider.accessibilityValue = label
        if !exposureSlider.isTracking { exposureSlider.value = Float(value) * 6 / 100 }
        exposureReset.isEnabled = exposureSlider.isEnabled && value != 0
    }
    private func selectExposure(_ value: Int) {
        guard value != displayedExposure, exposureSlider.isEnabled else { return }
        showExposure(value)
        onExposureChange?(value)
    }
    func updateExposure(_ value: Int?, ready: Bool, pending: Bool, locked: Bool,
                        phone: Bool, selectable: Bool) {
        route.configuration?.title = phone ? "手机" : "Mac"
        route.accessibilityLabel = phone ? "曝光处理位置，手机" : "曝光处理位置，Mac"
        route.isEnabled = ready && !pending && selectable && !locked
        route.menu = UIMenu(title: "曝光处理位置", children: [true, false].map { local in
            UIAction(title: local ? "手机" : "Mac", state: local == phone ? .on : .off) { [weak self] _ in
                if local != phone { self?.onExposureRoute?(local) }
            }
        })
        let compact = value != nil
        if exposureStack.isHidden == compact || actions.arrangedSubviews.isEmpty {
            exposureStack.isHidden = !compact
            if !compact { exitWidth.isActive = false }
            actions.axis = compact ? .horizontal : .vertical
            actions.spacing = compact ? 12 : 0
            exitButton.configuration?.title = compact ? nil : "断开串流"
            if compact { exitWidth.isActive = true }
        }
        preferredContentSize = CGSize(width: VideoGeometry.settingsSize.width,
                                      height: VideoGeometry.settingsSize.height + (compact ? 20 : 0))
        exposureLock.isEnabled = ready && value != nil && !pending
        exposureLock.setImage(UIImage(systemName: locked ? "lock.fill" : "lock.open"), for: .normal)
        exposureLock.accessibilityLabel = locked ? "解锁曝光补偿" : "锁定曝光补偿"
        exposureSlider.isEnabled = ready && value != nil && !locked
        exposureValue.textColor = pending ? StreamTheme.accent : .label
        if let value { showExposure(value) } else { displayedExposure = nil }
    }
    private func picker(_ value: String, available: Bool, changing: Bool) -> UIButton.Configuration {
        var config = UIButton.Configuration.plain()
        config.title = value
        config.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes
            result.font = .monospacedDigitSystemFont(ofSize: 15, weight: .medium)
            return result
        }
        config.contentInsets = .zero
        config.imagePlacement = .trailing
        config.imagePadding = 6
        config.showsActivityIndicator = changing
        if available && !changing {
            config.image = UIImage(systemName: "chevron.up.chevron.down", withConfiguration: UIImage.SymbolConfiguration(pointSize: 12, weight: .semibold))
        }
        return config
    }
    func updateCodec(current: String, options: [String], changing: Bool, ready: Bool) {
        func name(_ value: String) -> String {
            switch value {
            case "hevc_hdr": return "HEVC HDR"
            case "hevc": return "HEVC (H.265)"
            default: return "H.264"
            }
        }
        let available = ready && options.count > 1
        codec.configuration = picker(name(current), available: available, changing: changing)
        codec.accessibilityValue = changing ? "正在切换" : name(current)
        codec.accessibilityHint = available ? "切换编码，录制中的视频会自动分段" : "当前无法切换编码"
        codec.isEnabled = available && !changing
        codec.menu = available ? UIMenu(title: "切换编码时录像会自动分段", children: options.map { value in
            UIAction(title: name(value), subtitle: value == "hevc_hdr" ? "10 位 · BT.2020 · PQ" : "SDR",
                     state: value == current ? .on : .off) { [weak self] _ in
                guard value != current, self?.codec.isEnabled == true else { return }
                self?.onCodecSelection?(value)
            }
        }) : nil
    }
    func updateBitrate(current: Int?, options: [Int], changing: Bool, ready: Bool) {
        func rate(_ bps: Int) -> String {
            (bps.isMultiple(of: 1_000_000) ? String(bps / 1_000_000) :
                String(format: "%.2f", Double(bps) / 1_000_000)) + " Mbps"
        }
        let available = ready && !options.isEmpty
        let value = current.map(rate) ?? (ready ? "主机未提供" : "等待连接")
        bitrate.configuration = picker(value, available: available, changing: changing)
        bitrate.accessibilityValue = changing ? "正在更改，当前 " + value : value
        bitrate.accessibilityHint = available ? "选择主机视频编码目标码率" : "请连接支持调整码率的主机"
        bitrate.isEnabled = available && !changing
        // Do not use changesSelectionAsPrimaryAction. The host owns the checked value.
        bitrate.menu = available ? UIMenu(title: "目标视频码率", children: options.map { bps in
            UIAction(title: rate(bps), state: bps == current ? .on : .off) { [weak self] _ in
                guard bps != current, self?.bitrate.isEnabled == true else { return }
                self?.onBitrateSelection?(bps)
            }
        }) : nil
    }
    func updateRecording(_ state: StreamRecorder.State, canStart: Bool) {
        clock?.invalidate(); clock = nil
        var config = UIButton.Configuration.tinted()
        config.cornerStyle = .large
        config.imagePadding = 7
        config.baseBackgroundColor = .white
        config.baseForegroundColor = .white
        record.isEnabled = true
        record.accessibilityHint = nil
        switch state {
        case .idle, .saved, .failed:
            config.title = "开始全码率录制"
            config.image = UIImage(systemName: "record.circle")?.withTintColor(.systemRed, renderingMode: .alwaysOriginal)
            record.isEnabled = canStart
            record.accessibilityHint = "保存原始视频和游戏声音到相册"
        case .waiting:
            config.title = "等待关键帧 · 取消录制"
            config.image = UIImage(systemName: "xmark.circle")
        case .recording(let start):
            config.title = recordingTitle(start)
            config.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
                var result = attributes
                result.font = .monospacedDigitSystemFont(ofSize: 16, weight: .medium)
                return result
            }
            config.image = UIImage(systemName: "stop.circle.fill")?.withTintColor(.systemRed, renderingMode: .alwaysOriginal)
            clock = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] timer in
                guard let self else { timer.invalidate(); return }
                self.record.configuration?.title = self.recordingTitle(start)
            }
        case .saving:
            config.title = "正在保存录像"
            config.showsActivityIndicator = true
            record.isEnabled = false
        }
        record.configuration = config
    }
    private func recordingTitle(_ start: Date) -> String {
        let seconds = max(0, Int(-start.timeIntervalSinceNow))
        let time = seconds >= 3600
            ? String(format: "%d:%02d:%02d", seconds / 3600, seconds / 60 % 60, seconds % 60)
            : String(format: "%02d:%02d", seconds / 60, seconds % 60)
        return "停止并存入相册  " + time
    }
    private func action(_ title: String, image: String?, handler: @escaping () -> Void) -> UIButton {
        let button = UIButton(type: .system)
        var config = UIButton.Configuration.plain(); config.title = title
        config.image = image.flatMap { UIImage(systemName: $0) }; config.imagePadding = 6
        config.baseForegroundColor = StreamTheme.accent
        config.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes; result.font = .systemFont(ofSize: 14); return result
        }
        button.configuration = config
        button.addAction(UIAction { _ in handler() }, for: .touchUpInside)
        return button
    }
    private func showDetails(_ showing: Bool) {
        heading.text = showing ? "画布信息" : "串流设置"
        back.isHidden = !showing; info.isHidden = showing
        scroll.isHidden = showing; detailsStack.isHidden = !showing
        if showing { details.text = profileProvider?() ?? profileText }
    }
    override func accessibilityPerformEscape() -> Bool { onContinue?(); return true }
}
