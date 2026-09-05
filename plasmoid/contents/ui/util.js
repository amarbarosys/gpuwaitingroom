.pragma library

// Bytes -> GiB, 1 decimal. Missing/null values render as "?" everywhere in
// the applet so a partial state.json never looks like an error.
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
    return Math.round(v) + " W"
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
