import Foundation
import Testing

@testable import Autoklipp

@Suite("Rating request")
struct ReviewPromptTests {
    private func defaults() -> UserDefaults {
        let name = "ReviewPromptTests-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        defaults.removePersistentDomain(forName: name)
        return defaults
    }

    @Test func asksFromTheSecondSavedFilmOncePerVersion() {
        let defaults = defaults()
        #expect(!ReviewPrompt.recordSavedFilm(defaults: defaults, version: "1.3"))
        #expect(ReviewPrompt.recordSavedFilm(defaults: defaults, version: "1.3"))
        #expect(!ReviewPrompt.recordSavedFilm(defaults: defaults, version: "1.3"))
        #expect(!ReviewPrompt.recordSavedFilm(defaults: defaults, version: "1.3"))
        // A new version may ask again, on its first saved film.
        #expect(ReviewPrompt.recordSavedFilm(defaults: defaults, version: "1.4"))
        #expect(!ReviewPrompt.recordSavedFilm(defaults: defaults, version: "1.4"))
    }
}
