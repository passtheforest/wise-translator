// 슬기로운 소리번역기 — macOS 시스템 소리 도우미
// stdout으로 16kHz 모노 16bit PCM을 계속 내보내고, 준비되면 stderr에 READY를 씁니다.
//
// 방식 두 가지
//  1) Core Audio 프로세스 탭 (macOS 14.2+, 기본): '시스템 오디오 녹음' 권한 하나만 필요.
//     화면 기록 권한·'윈도우 선택기 우회' 창이 뜨지 않음.
//  2) ScreenCaptureKit (macOS 13~14.1 또는 1이 안 될 때): '화면 및 시스템 오디오 기록' 권한 필요.
//
// 옵션
//  --backend            : 쓸 방식(coreaudio / screencapture) 출력
//  --audio-preflight    : 시스템 오디오 녹음 권한 GRANTED / DENIED / UNKNOWN
//  --audio-request      : macOS 허용 창을 띄우고 답을 기다려 GRANTED / DENIED 출력
//  --preflight/--request: 화면 기록 권한 (ScreenCaptureKit 방식용)
//  --screencapture      : ScreenCaptureKit 방식 강제

import Foundation
import ScreenCaptureKit
import CoreMedia
import AVFoundation
import CoreGraphics
import CoreAudio
import AudioToolbox

let targetFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!

func writeErr(_ s: String) {
    FileHandle.standardError.write(Data((s + "\n").utf8))
}

/// AVAudioPCMBuffer → 16kHz 모노 int16 → stdout
final class PCMWriter {
    private var converter: AVAudioConverter?
    private var sourceFormat: AVAudioFormat?

    func write(_ inBuffer: AVAudioPCMBuffer) {
        let inFormat = inBuffer.format
        if sourceFormat == nil || sourceFormat != inFormat {
            sourceFormat = inFormat
            converter = AVAudioConverter(from: inFormat, to: targetFormat)
        }
        guard let converter = converter, inBuffer.frameLength > 0 else { return }
        let ratio = targetFormat.sampleRate / inFormat.sampleRate
        let outCapacity = AVAudioFrameCount(Double(inBuffer.frameLength) * ratio) + 64
        guard let outBuffer = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outCapacity) else { return }

        var error: NSError?
        var consumed = false
        converter.convert(to: outBuffer, error: &error) { _, outStatus in
            if consumed {
                outStatus.pointee = .noDataNow
                return nil
            }
            consumed = true
            outStatus.pointee = .haveData
            return inBuffer
        }
        if error == nil, outBuffer.frameLength > 0, let ch = outBuffer.int16ChannelData?[0] {
            FileHandle.standardOutput.write(Data(bytes: ch, count: Int(outBuffer.frameLength) * 2))
        }
    }
}

// MARK: - 시스템 오디오 녹음 권한 (TCC, 공개 API가 없어 TCC.framework 함수를 직접 부름)

enum AudioPermission {
    private static let service = "kTCCServiceAudioCapture" as CFString
    private static let handle = dlopen("/System/Library/PrivateFrameworks/TCC.framework/Versions/A/TCC", RTLD_NOW)

    /// 0 = 허용, 1 = 거절, 그 밖 = 아직 묻지 않음
    static func preflight() -> String {
        typealias Fn = @convention(c) (CFString, CFDictionary?) -> Int
        guard let h = handle, let sym = dlsym(h, "TCCAccessPreflight") else { return "UNKNOWN" }
        let r = unsafeBitCast(sym, to: Fn.self)(service, nil)
        return r == 0 ? "GRANTED" : (r == 1 ? "DENIED" : "UNKNOWN")
    }

    static func request() -> String {
        typealias Fn = @convention(c) (CFString, CFDictionary?, @escaping @convention(block) (Bool) -> Void) -> Void
        guard let h = handle, let sym = dlsym(h, "TCCAccessRequest") else { return "UNKNOWN" }
        let sem = DispatchSemaphore(value: 0)
        var granted = false
        unsafeBitCast(sym, to: Fn.self)(service, nil) { ok in
            granted = ok
            sem.signal()
        }
        _ = sem.wait(timeout: .now() + 180)
        return granted ? "GRANTED" : "DENIED"
    }
}

// MARK: - 1) Core Audio 프로세스 탭

@available(macOS 14.2, *)
final class ProcessTapCapture {
    private var tapID = AudioObjectID(kAudioObjectUnknown)
    private var aggregateID = AudioObjectID(kAudioObjectUnknown)
    private var ioProcID: AudioDeviceIOProcID?
    private var tapFormat: AVAudioFormat?
    private let writer = PCMWriter()
    private let queue = DispatchQueue(label: "com.passtheforest.soundtranslator.tap")

    struct TapError: Error, CustomStringConvertible {
        let step: String
        let status: OSStatus
        var description: String { "\(step) 실패 (OSStatus \(status))" }
    }

    private func check(_ status: OSStatus, _ step: String) throws {
        if status != noErr { throw TapError(step: step, status: status) }
    }

    private func defaultOutputUID() throws -> String {
        var deviceID = AudioObjectID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultSystemOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        try check(AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &deviceID),
                  "기본 출력 장치 찾기")
        var uid: Unmanaged<CFString>?
        size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        addr.mSelector = kAudioDevicePropertyDeviceUID
        try check(AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, &uid), "출력 장치 UID 읽기")
        guard let u = uid?.takeRetainedValue() else { throw TapError(step: "출력 장치 UID 없음", status: -1) }
        return u as String
    }

    func start() throws {
        let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
        desc.uuid = UUID()
        desc.name = "SoundTranslatorTap"
        desc.isPrivate = true
        desc.muteBehavior = .unmuted
        try check(AudioHardwareCreateProcessTap(desc, &tapID), "오디오 탭 만들기")

        var asbd = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioTapPropertyFormat,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        try check(AudioObjectGetPropertyData(tapID, &addr, 0, nil, &size, &asbd), "탭 형식 읽기")
        guard let fmt = AVAudioFormat(streamDescription: &asbd) else {
            throw TapError(step: "탭 형식 해석", status: -1)
        }
        tapFormat = fmt

        let outputUID = try defaultOutputUID()
        let aggregate: [String: Any] = [
            kAudioAggregateDeviceNameKey: "SoundTranslatorAggregate",
            kAudioAggregateDeviceUIDKey: UUID().uuidString,
            kAudioAggregateDeviceMainSubDeviceKey: outputUID,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outputUID]],
            kAudioAggregateDeviceTapListKey: [[
                kAudioSubTapDriftCompensationKey: true,
                kAudioSubTapUIDKey: desc.uuid.uuidString,
            ]],
        ]
        try check(AudioHardwareCreateAggregateDevice(aggregate as CFDictionary, &aggregateID), "가상 장치 만들기")

        try check(AudioDeviceCreateIOProcIDWithBlock(&ioProcID, aggregateID, queue) { [weak self] _, inInput, _, _, _ in
            guard let self = self, let fmt = self.tapFormat,
                  let buf = AVAudioPCMBuffer(pcmFormat: fmt, bufferListNoCopy: inInput, deallocator: nil) else { return }
            self.writer.write(buf)
        }, "소리 받기 연결")
        try check(AudioDeviceStart(aggregateID, ioProcID), "소리 받기 시작")
    }

    func stop() {
        if let proc = ioProcID {
            AudioDeviceStop(aggregateID, proc)
            AudioDeviceDestroyIOProcID(aggregateID, proc)
        }
        if aggregateID != kAudioObjectUnknown { AudioHardwareDestroyAggregateDevice(aggregateID) }
        if tapID != kAudioObjectUnknown { AudioHardwareDestroyProcessTap(tapID) }
    }
}

// MARK: - 2) ScreenCaptureKit

@available(macOS 13.0, *)
final class SCKOutput: NSObject, SCStreamOutput, SCStreamDelegate {
    private let writer = PCMWriter()

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio, CMSampleBufferDataIsReady(sampleBuffer),
              let formatDesc = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(formatDesc),
              let inFormat = AVAudioFormat(streamDescription: asbdPtr) else { return }
        let frameCount = AVAudioFrameCount(CMSampleBufferGetNumSamples(sampleBuffer))
        guard frameCount > 0, let inBuffer = AVAudioPCMBuffer(pcmFormat: inFormat, frameCapacity: frameCount) else { return }
        inBuffer.frameLength = frameCount
        let status = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sampleBuffer, at: 0, frameCount: Int32(frameCount), into: inBuffer.mutableAudioBufferList)
        guard status == noErr else { return }
        writer.write(inBuffer)
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        writeErr("SCStream stopped: \(error.localizedDescription)")
        exit(1)
    }
}

@available(macOS 13.0, *)
func runScreenCapture() async {
    do {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        guard let display = content.displays.first else {
            writeErr("No display found for audio capture.")
            exit(1)
        }
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let config = SCStreamConfiguration()
        config.capturesAudio = true
        config.excludesCurrentProcessAudio = true
        config.sampleRate = 48000
        config.channelCount = 2
        config.width = 2
        config.height = 2
        config.minimumFrameInterval = CMTime(value: 1, timescale: 1)

        let output = SCKOutput()
        let stream = SCStream(filter: filter, configuration: config, delegate: output)
        try stream.addStreamOutput(output, type: .audio, sampleHandlerQueue: DispatchQueue(label: "sck.audio"))
        try await stream.startCapture()
        writeErr("READY")
        while true { try? await Task.sleep(nanoseconds: 3_600_000_000_000) }
    } catch {
        if !CGPreflightScreenCaptureAccess() {
            writeErr("PERMISSION_DENIED")
            exit(2)
        }
        writeErr("Failed to start macOS audio tap: \(error.localizedDescription)")
        exit(1)
    }
}

// MARK: - main

func coreAudioAvailable() -> Bool {
    if #available(macOS 14.2, *) { return true }
    return false
}

@available(macOS 13.0, *)
@main
struct MacAudioTap {
    static func main() async {
        let args = CommandLine.arguments
        if args.contains("--backend") {
            print(coreAudioAvailable() && !args.contains("--screencapture") ? "coreaudio" : "screencapture")
            exit(0)
        }
        if args.contains("--audio-preflight") { print(AudioPermission.preflight()); exit(0) }
        if args.contains("--audio-request") { print(AudioPermission.request()); exit(0) }
        if args.contains("--preflight") { print(CGPreflightScreenCaptureAccess() ? "GRANTED" : "DENIED"); exit(0) }
        if args.contains("--request") { print(CGRequestScreenCaptureAccess() ? "GRANTED" : "DENIED"); exit(0) }

        signal(SIGTERM) { _ in exit(0) }

        if coreAudioAvailable() && !args.contains("--screencapture") {
            if #available(macOS 14.2, *) {
                if AudioPermission.preflight() == "DENIED" {
                    writeErr("AUDIO_PERMISSION_DENIED")
                    exit(3)
                }
                let tap = ProcessTapCapture()
                do {
                    try tap.start()
                    writeErr("READY")
                    while true { try? await Task.sleep(nanoseconds: 3_600_000_000_000) }
                } catch {
                    tap.stop()
                    writeErr("COREAUDIO_FAILED \(error)")
                    exit(4)
                }
            }
        }
        await runScreenCapture()
    }
}
