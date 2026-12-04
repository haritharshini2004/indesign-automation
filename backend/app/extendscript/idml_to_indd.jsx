// ExtendScript: open the GENERATED template-preserving IDML, save it as .indd and export a PDF.
// Nothing is rebuilt or repositioned here - the IDML already carries the template's frames/styles/masters.
#include "_json_shim.jsxinc"
var __scriptArgs = arguments;
(function (arguments) {
    if (arguments.length < 3) return;
    var idmlPath = File(arguments[0]);
    var outIndd = File(arguments[1]);
    var outPdf = File(arguments[2]);

    var prevUI = app.scriptPreferences.userInteractionLevel;
    app.scriptPreferences.userInteractionLevel = UserInteractionLevels.NEVER_INTERACT;
    var doc = null;
    try {
        doc = app.open(idmlPath, false);
        doc.save(outIndd);
        doc.exportFile(ExportFormat.PDF_TYPE, outPdf);
        doc.close(SaveOptions.NO);
    } catch (e) {
        var ef = File(outIndd.fsName + ".error.txt");
        ef.encoding = "UTF-8"; ef.open("w");
        ef.write(String(e) + (e.line ? " (line " + e.line + ")" : ""));
        ef.close();
        try { if (doc && doc.isValid) doc.close(SaveOptions.NO); } catch (_) {}
    } finally {
        app.scriptPreferences.userInteractionLevel = prevUI;
    }
})(__scriptArgs);
