.pragma library

// amarbaro design tokens, copied from amarbaroHQ/brand/tokens.css (Carbon Dark
// Deck = default, light = the AA-darkened olive set). Pick by the Plasma
// theme's lightness so the widget follows the desktop's dark/light choice.
// positiveTextColor / neutralTextColor / negativeTextColor mirror Kirigami's
// names so Util.levelColor takes either palette: ok = brand olive, warn, alert.

var radiusSm = 2
var radius = 4
var radiusMd = 6

// QML hex alpha is #AARRGGBB
var dark = {
    dark: true,
    bg: "#080B10", bgSubtle: "#0C1017", surface: "#0F141D", surfaceHover: "#161D2A", surfaceActive: "#1D2636",
    border: "#1E2736", borderSubtle: "#141B24", borderAccent: "#599DAE51",
    accent: "#9DAE51", accentLight: "#B5C862", accentSoft: "#1F9DAE51", accentGlow: "#389DAE51",
    text1: "#F3F6FA", text2: "#94A3B8", text3: "#77879E", textInverse: "#080B10",
    alert: "#EF4444", alertSoft: "#26EF4444", warning: "#F59E0B", warningSoft: "#26F59E0B", success: "#22C55E"
}

var light = {
    dark: false,
    bg: "#F5F7F9", bgSubtle: "#EAEEF2", surface: "#FFFFFF", surfaceHover: "#F0F3F6", surfaceActive: "#E4E9EE",
    border: "#D0D8E2", borderSubtle: "#E2E8F0", borderAccent: "#5955661F",
    accent: "#55661F", accentLight: "#637824", accentSoft: "#1A55661F", accentGlow: "#2E55661F",
    text1: "#0A0F16", text2: "#334155", text3: "#5A687D", textInverse: "#FFFFFF",
    alert: "#DC2626", alertSoft: "#1FDC2626", warning: "#A95D05", warningSoft: "#1FA95D05", success: "#15803D"
}

dark.positiveTextColor = dark.accent
dark.neutralTextColor = dark.warning
dark.negativeTextColor = dark.alert
light.positiveTextColor = light.accent
light.neutralTextColor = light.warning
light.negativeTextColor = light.alert

// bg: any colour with hslLightness (Kirigami.Theme.backgroundColor)
function pick(bg) {
    return bg.hslLightness < 0.5 ? dark : light
}

// JetBrains Mono for numbers and section labels, as on amarbaro.com; the Nerd Font
// build is what this machine has installed (Qt falls back to the default font if absent).
var monoFamily = "JetBrainsMono Nerd Font"
