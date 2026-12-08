import AVFoundation
import ClipCore
import Darwin
import Foundation
import SwiftUI
import Testing
import UIKit

@testable import Autoklipp

/// A longer film exported while it is on screen, as in two columns on iPhone Duo, where the
/// film stays next to the export. A longer film that played on while it was exported made the
/// app crash there, so starting an export pauses the film and keeps it paused until it is done.
///
/// The first part does what the app did before, the film playing on during the export, and only
/// logs what that costs: memory, how far the export gets, and how many times the compositor is
/// started (once for the export, and again each time the preview reads its frames anew). A
/// simulator has no memory limit like a phone's, so the crash itself is not expected here. The
/// second part goes through the app as it is now.
@Suite("Export while the film is on screen", .serialized)
@MainActor
struct ExportWhileShownTests {
    /// How long each part lets the export run: a slow simulator needs minutes for the whole film,
    /// and the comparison does not need it.
    static let exportTime: Duration = .seconds(30)

    @Test(.timeLimit(.minutes(10)))
    func startingAnExportPausesTheFilmUntilItIsDone() async throws {
        let model = AppModel(inMemory: true)
        try model.draft.storage.prepare()
        defer { model.draft.storage.removeAll() }
        let media = try await TestMedia.mixedSet(count: 30, in: model.draft.storage.mediaDirectory)
        let song = MusicCatalog.defaultTrack?.choice
        let edl = FilmGenerator.plan(GenerationInput(media: media, targetDuration: 120, style: .travel, song: song, seed: 1, format: .portrait))
        let previewFilm = try await FilmGenerator.build(edl, media: media, song: song, settings: .preview(.portrait))
        model.draft.media = media
        model.draft.edl = edl
        print("playback during export: a film of \(Int(edl.duration)) s with \(edl.clips.count) clips")

        let trace = TraceLines()
        ClipCompositor.trace = { trace.append($0) }
        defer { ClipCompositor.trace = nil }
        let scene = try #require(UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first)
        let window = UIWindow(windowScene: scene)
        window.frame = scene.coordinateSpace.bounds
        defer {
            window.isHidden = true
            window.rootViewController = nil
        }

        // Before: the export starts while the film plays, and the film plays on.
        let before = PreviewSession(edl: edl, built: previewFilm)
        model.preview = before
        window.rootViewController = UIHostingController(rootView: ScrollView { FilmPlayerSection(session: before) }.environment(model))
        window.makeKeyAndVisible()
        await Self.startPlaying(before, in: window)
        let exportFilm = try await FilmGenerator.build(edl, media: media, song: song, settings: RenderSettings(format: .portrait, resolution: .hd1080))
        let run = ExportRun()
        let url = model.draft.storage.exportDirectory.appending(path: "playing.mp4")
        try FileManager.default.createDirectory(at: model.draft.storage.exportDirectory, withIntermediateDirectories: true)
        let playing = await Self.measure(before, in: window, trace: trace, isDone: { run.done }, progress: { run.progress }) {
            Task {
                do {
                    try await VideoExporter.export(exportFilm, resolution: .hd1080, to: url) { value in
                        Task { @MainActor in run.progress = value }
                    }
                    run.finished = true
                } catch {
                    run.failure = "\(error)"
                }
                run.done = true
            }
        }
        before.pause()
        print("playback during export, film playing: \(playing.summary), finished: \(run.finished), error: \(run.failure ?? "none")")

        // Now: through the app, in two columns, where the film stays next to the export.
        let shown = PreviewSession(edl: edl, built: previewFilm)
        model.layout = .columns
        model.path = [.media, .length, .style, .preview]
        model.preview = shown
        window.rootViewController = UIHostingController(rootView: ScrollView { FilmPlayerSection(session: shown) }.environment(model))
        await Self.startPlaying(shown, in: window)
        model.show(.export)
        let job = try #require(model.export)
        job.asksToNotify = false
        #expect(model.isFilmOnScreen, "the film is next to the export")

        let paused = await Self.measure(shown, in: window, trace: trace, isDone: { !job.isExporting }, progress: { job.progress }) {
            model.startExport()
            #expect(job.isExporting)
            #expect(!shown.isPlaying, "starting the export pauses the film")
            #expect(!model.isFilmOnScreen, "and it counts as off screen, so nothing starts it again meanwhile")
            // The system's own controls play the player directly; the film is paused again.
            shown.player.play()
            return nil
        }
        let exported: Bool
        if case .finished = job.phase { exported = true } else { exported = false }
        print("playback during export, film paused: \(paused.summary), finished: \(exported), message: \(job.message ?? "none")")
        #expect(!shown.isPlaying, "the film does not play while it is exported")
        #expect(paused.filmMoved < 0.5, "the film stayed where it was")
        #expect(paused.progress > 0, "the export went on")
        #expect(job.message == nil)

        // Closing the export (which cancels one still running) lets the film play again; it does
        // not start on its own.
        model.closeExport()
        #expect(!model.isExporting)
        // The cancelled export stops, so nothing of it goes on into the next tests.
        for _ in 0..<100 where job.isExporting {
            try await Task.sleep(for: .milliseconds(100))
        }
        #expect(!job.isExporting, "the cancelled export stopped")
        #expect(model.isFilmOnScreen)
        #expect(!shown.isPlaying)
        shown.play()
        #expect(shown.isPlaying)
        shown.pause()
        model.preview = nil
    }

    /// Plays the film on screen until it has moved on, and where the app draws it, until frames
    /// come. Logs only: some simulators show no video at all (see PlaybackTests).
    static func startPlaying(_ session: PreviewSession, in window: UIWindow) async {
        try? await Task.sleep(for: .milliseconds(500))
        session.play()
        for _ in 0..<40 {
            try? await Task.sleep(for: .milliseconds(200))
            let drawn = PlaybackTests.views(of: PulledFrameView.self, in: window).reduce(0) { $0 + $1.framesDrawn }
            if session.player.currentTime().seconds > 1, !session.drawsFramesItself || drawn > 10 { return }
        }
    }

    struct Measurement {
        var elapsed: Duration
        var progress: Double
        var footprintBefore: UInt64
        var peak: UInt64
        var footprintAfter: UInt64
        var compositorStarts: Int
        var filmMoved: Double
        var framesDrawn: Int
        var drawsFramesItself: Bool

        var summary: String {
            let mb = { (bytes: UInt64) in "\(bytes / 1_048_576) MB" }
            let seconds = Double(elapsed.components.seconds) + Double(elapsed.components.attoseconds) / 1e18
            return "export \(Int(progress * 100)) % in \(Int(seconds)) s, memory \(mb(footprintBefore)) before, "
                + "peak \(mb(peak)), \(mb(footprintAfter)) after; compositor started \(compositorStarts) times; "
                + "film moved \(Int(filmMoved)) s, \(framesDrawn) frames drawn, draws frames itself: \(drawsFramesItself)"
        }
    }

    /// Starts an export and samples memory until it is done or `exportTime` is over; one still
    /// running then is cancelled.
    static func measure(
        _ session: PreviewSession, in window: UIWindow, trace: TraceLines,
        isDone: () -> Bool, progress: () -> Double, start: () -> Task<Void, Never>?
    ) async -> Measurement {
        let startsBefore = trace.lines.filter { $0.hasPrefix("render context") }.count
        let drawnBefore = PlaybackTests.views(of: PulledFrameView.self, in: window).reduce(0) { $0 + $1.framesDrawn }
        let timeBefore = session.player.currentTime().seconds
        let footprintBefore = footprint()
        var peak = footprintBefore
        let clock = ContinuousClock()
        let started = clock.now
        let task = start()
        while !isDone(), clock.now - started < exportTime {
            try? await Task.sleep(for: .milliseconds(200))
            peak = max(peak, footprint())
        }
        let elapsed = clock.now - started
        let reached = progress()
        let timeAfter = session.player.currentTime().seconds
        let drawnAfter = PlaybackTests.views(of: PulledFrameView.self, in: window).reduce(0) { $0 + $1.framesDrawn }
        task?.cancel()
        _ = await task?.value
        // Lets what the export held go before memory is read again.
        try? await Task.sleep(for: .seconds(2))
        return Measurement(
            elapsed: elapsed, progress: reached, footprintBefore: footprintBefore, peak: peak, footprintAfter: footprint(),
            compositorStarts: trace.lines.filter { $0.hasPrefix("render context") }.count - startsBefore,
            filmMoved: timeAfter - timeBefore, framesDrawn: drawnAfter - drawnBefore, drawsFramesItself: session.drawsFramesItself
        )
    }

    /// The memory the system counts against the app (its limit on a phone).
    static func footprint() -> UInt64 {
        var info = task_vm_info_data_t()
        var count = mach_msg_type_number_t(MemoryLayout<task_vm_info_data_t>.size / MemoryLayout<integer_t>.size)
        let result = withUnsafeMutablePointer(to: &info) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                task_info(mach_task_self_, task_flavor_t(TASK_VM_INFO), $0, &count)
            }
        }
        return result == KERN_SUCCESS ? info.phys_footprint : 0
    }
}

/// The state of an export started by the test itself.
@MainActor
final class ExportRun {
    var progress = 0.0
    var done = false
    var finished = false
    var failure: String?
}
