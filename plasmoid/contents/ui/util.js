.pragma library

// Bytes -> GiB, 1 decimal. Missing/null values render as "?" everywhere in
// the applet so a partial state.json never looks like an error.
// ring, bar and temperature colour by fill (Mario 2026-11-17): green below 15 %, blue 15-25, pink 25-50,
// purple 50-85, red from 85; `crit` still forces red earlier (thermal hold passes 0). `warn` is kept for callers.
var LEVELS = [[0.15, "#3fb950"], [0.25, "#4aa3ff"], [0.50, "#ff6fb5"], [0.85, "#a371f7"]]
var LEVEL_RED = "#f85149"
function levelColor(frac, warn, crit, theme) {
    if (frac >= crit)
        return LEVEL_RED
    for (var i = 0; i < LEVELS.length; i++)
        if (frac < LEVELS[i][0])
            return LEVELS[i][1]
    return LEVEL_RED
}

function formatGiB(bytes) {
    if (bytes === null || bytes === undefined)
        return "?"
    return (bytes / 1073741824).toFixed(1)
}

function formatPercent(v) {
    if (v === null || v === undefined)
        return "?"
    return Math.round(v) + "%"
}

function formatTemp(v) {
    if (v === null || v === undefined)
        return "?"
    return Math.round(v) + "°C"
}

function formatPower(v) {
    if (v === null || v === undefined)
        return "?"
    return Math.round(v) + "\u00a0W"
}

function formatElapsed(s) {
    if (s === null || s === undefined)
        return "?"
    var total = Math.max(0, Math.floor(s))
    var m = Math.floor(total / 60)
    var sec = total % 60
    return m > 0 ? (m + "m " + sec + "s") : (sec + "s")
}

// predicted_wall_s / predicted_remaining_s are already cumulative wall-clock
// seconds as computed by the daemon; the widget only formats them.
function formatEta(s) {
    if (s === null || s === undefined)
        return null
    return "in ~" + Math.round(s) + "s"
}

// Seconds -> "45s", "12m", "2h 5m": for ages and ETAs where seconds are noise.
function formatShort(s) {
    if (s === null || s === undefined || isNaN(s))
        return "?"
    s = Math.max(0, Math.round(s))
    if (s < 90)
        return s + "s"
    if (s < 5400)
        return Math.round(s / 60) + "m"
    return Math.floor(s / 3600) + "h " + Math.round((s % 3600) / 60) + "m"
}

// progress {frac, eta_s, source}: "62% · ~6m left (history)". A timeout
// source is only an upper bound, so it never claims an ETA.
function formatProgress(p) {
    if (!p)
        return ""
    var out = Math.round(p.frac * 100) + "%"
    if (p.eta_s !== null && p.eta_s !== undefined)
        out += " · ~" + formatShort(p.eta_s) + " left"
    return out + " (" + (p.source === "timeout" ? "timeout bound" : p.source) + ")"
}

// cpu-room job: "2.0 of 2 threads · 0.3 GB peak of 1 · 0.4 CPU-min"
function formatCpuUse(job) {
    var c = job.cpu || {}
    var now = c.cores_now !== null && c.cores_now !== undefined ? c.cores_now.toFixed(1) : "?"
    return now + " of " + (job.cores || 1) + " threads · "
           + (c.peak_rss_gb || 0).toFixed(2) + " GB peak of " + (job.mem_gb || 1)
           + " · " + ((c.cpu_s || 0) / 60).toFixed(1) + " CPU-min"
}

// Per-job colour: the same hue on the gauge segment and the job's chip.
// Hues spaced for distinctness; lightness follows the theme so a chip reads
// on a light and on a dark panel.
var JOB_HUES = [205, 28, 285, 50, 330, 245, 185, 65]  // no green or red: those are the level colours
function jobColor(i, dark) {
    return Qt.hsla(JOB_HUES[i % JOB_HUES.length] / 360, 0.7, dark ? 0.62 : 0.45, 1)
}

// 0.0..1.0 of a value against a total; 0 when either is missing.
function frac(v, total) {
    return v && total ? Math.max(0, Math.min(1, v / total)) : 0
}

// "30°C · 65 W" from what is known; an unreadable sensor is left out instead of shown as "?"
function tempPower(temp, power) {
    var out = []
    if (temp !== null && temp !== undefined)
        out.push(formatTemp(temp))
    if (power !== null && power !== undefined)
        out.push(formatPower(power))
    return out.join(" · ")
}
