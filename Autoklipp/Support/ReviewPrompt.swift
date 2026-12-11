import Foundation

/// When to ask for an App Store rating: after a film is saved to Photos, from the second saved
/// film on, and at most once per app version. The system decides whether the request is shown
/// (at most three times a year), so this only keeps the app from asking too eagerly.
enum ReviewPrompt {
    static let savedFilmsKey = "reviewPrompt.savedFilms"
    static let askedVersionKey = "reviewPrompt.askedVersion"
    static let filmsBeforeAsking = 2

    /// Counts a saved film; true when the app should ask for a rating now.
    static func recordSavedFilm(
        defaults: UserDefaults = .standard,
        version: String = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "?"
    ) -> Bool {
        let saved = defaults.integer(forKey: savedFilmsKey) + 1
        defaults.set(saved, forKey: savedFilmsKey)
        guard saved >= filmsBeforeAsking, defaults.string(forKey: askedVersionKey) != version else { return false }
        defaults.set(version, forKey: askedVersionKey)
        return true
    }
}
