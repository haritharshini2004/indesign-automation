// ExtendScript: Export a clean .idml copy from an .indd/.indt template without modifying it.
#include "_json_shim.jsxinc"
var __scriptArgs = arguments;
(function (arguments) {
    if (arguments.length < 2) return;
    var templatePath = File(arguments[0]);
    var outIdmlPath = File(arguments[1]);

    var prevUI = app.scriptPreferences.userInteractionLevel;
    app.scriptPreferences.userInteractionLevel = UserInteractionLevels.NEVER_INTERACT;
    try {
        var doc = app.open(templatePath, false);
        doc.exportFile(ExportFormat.INDESIGN_MARKUP, outIdmlPath);
        doc.close(SaveOptions.NO);
    } catch (e) {
        var ef = File(outIdmlPath.fsName + ".error.txt");
        ef.encoding = "UTF-8"; ef.open("w");
        ef.write(String(e) + (e.line ? " (line " + e.line + ")" : ""));
        ef.close();
        try { if (typeof doc !== "undefined" && doc && doc.isValid) doc.close(SaveOptions.NO); } catch (_) {}
    } finally {
        app.scriptPreferences.userInteractionLevel = prevUI;
    }
})(__scriptArgs);
