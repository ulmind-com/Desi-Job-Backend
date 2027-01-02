"""Options available in the profile photo editor."""
PHOTO_OPTIONS = {
    "avatars": [
        {"id": "professional-" + str(i), "label": label, "url": "/avatars/professional-" + str(i) + ".svg"}
        for i, label in enumerate([
            "Masculine · navy", "Feminine · charcoal", "Masculine · teal",
            "Feminine · blue", "Masculine · charcoal", "Feminine · teal"
        ], 1)
    ],
    "frames": [
        {"key": "original", "label": "Original", "color": "", "text": ""},
        {"key": "open", "label": "Open to work", "color": "#287642", "text": "#OPENTOWORK"},
        {"key": "hiring", "label": "Hiring", "color": "#7443b4", "text": "#HIRING"},
    ],
    "filters": [
        {"key": "original", "label": "Original", "brightness": 100, "contrast": 100, "saturation": 100},
        {"key": "studio", "label": "Studio", "brightness": 105, "contrast": 105, "saturation": 90},
        {"key": "spotlight", "label": "Spotlight", "brightness": 110, "contrast": 115, "saturation": 110},
        {"key": "classic", "label": "Classic", "brightness": 100, "contrast": 120, "saturation": 105},
        {"key": "mono", "label": "Mono", "brightness": 105, "contrast": 110, "saturation": 0},
    ],
}
