import Foundation
import ScreenCaptureKit
import CoreMedia
import AVFoundation

@available(macOS 13.0, *)
final class AudioTapOutput: NSObject, SCStreamOutput, SCStreamDelegate {
    private let targetSampleRate: Double = 16000.0
    private var converter: AVAudioConverter?
    private var sourceFormat: AVAudioFormat?
    private lazy var targetFormat: AVAudioFormat = {
        AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: targetSampleRate,
            channels: 1,
            interleaved: true
        )!
    }()

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio else { return }
        guard CMSampleBufferDataIsReady(sampleBuffer) else { return }
        guard let formatDesc = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(formatDesc) else {
            return
        }

        let inFormat = AVAudioFormat(streamDescription: asbdPtr)
        guard let inFormat = inFormat else { return }

        if sourceFormat == nil || sourceFormat != inFormat {
            sourceFormat = inFormat
            converter = AVAudioConverter(from: inFormat, to: targetFormat)
        }
        guard let converter = converter else { return }

        let frameCount = AVAudioFrameCount(CMSampleBufferGetNumSamples(sampleBuffer))
        guard frameCount > 0,
              let inBuffer = AVAudioPCMBuffer(pcmFormat: inFormat, frameCapacity: frameCount) else {
            return
        }
        inBuffer.frameLength = frameCount

        let status = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sampleBuffer,
            at: 0,
            frameCount: Int32(frameCount),
            into: inBuffer.mutableAudioBufferList
        )
        guard status == noErr else { return }

        let ratio = targetSampleRate / inFormat.sampleRate
        let outCapacity = AVAudioFrameCount(Double(frameCount) * ratio) + 64
        guard let outBuffer = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outCapacity) else {
            return
        }

        var error: NSError?
        var inputConsumed = false
        converter.convert(to: outBuffer, error: &error) { _, outStatus in
            if inputConsumed {
                outStatus.pointee = .noDataNow
                return nil
            }
            inputConsumed = true
            outStatus.pointee = .haveData
            return inBuffer
        }

        if error == nil, outBuffer.frameLength > 0, let int16Data = outBuffer.int16ChannelData?[0] {
            let byteCount = Int(outBuffer.frameLength) * MemoryLayout<Int16>.size
            let data = Data(bytes: int16Data, count: byteCount)
            FileHandle.standardOutput.write(data)
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        let msg = "SCStream stopped: \(error.localizedDescription)\n"
        FileHandle.standardError.write(Data(msg.utf8))
        exit(1)
    }
}

@available(macOS 13.0, *)
@main
struct MacAudioTap {
    static func main() async {
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            guard let display = content.displays.first else {
                FileHandle.standardError.write(Data("No display found for audio capture.\n".utf8))
                exit(1)
            }

            let filter = SCContentFilter(display: display, excludingWindows: [])
            let config = SCStreamConfiguration()
            config.capturesAudio = true
            config.excludesCurrentProcessAudio = true
            config.sampleRate = 48000
            config.channelCount = 2
            // 비디오 캡처 부하 최소화
            config.width = 2
            config.height = 2
            config.minimumFrameInterval = CMTime(value: 1, timescale: 1)

            let output = AudioTapOutput()
            let stream = SCStream(filter: filter, configuration: config, delegate: output)
            let queue = DispatchQueue(label: "com.wise-translator.audiotap")
            try stream.addStreamOutput(output, type: .audio, sampleHandlerQueue: queue)
            try await stream.startCapture()

            FileHandle.standardError.write(Data("READY\n".utf8))

            // 종료 시그널까지 대기
            await withCheckedContinuation { (_: CheckedContinuation<Void, Never>) in }
        } catch {
            let msg = "Failed to start macOS audio tap: \(error.localizedDescription)\n"
            FileHandle.standardError.write(Data(msg.utf8))
            exit(1)
        }
    }
}
