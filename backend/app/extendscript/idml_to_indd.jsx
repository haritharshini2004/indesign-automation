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
        // Relink any image links to the sibling Links folder so images load cleanly in INDD and PDF
        var linksFolder = Folder(idmlPath.parent.fsName + "/Links");
        if (linksFolder.exists) {
            for (var li = 0; li < doc.links.length; li++) {
                try {
                    var lnk = doc.links[li];
                    if (lnk.status !== LinkStatus.NORMAL) {
                        var cand = File(linksFolder.fsName + "/" + lnk.name);
                        if (cand.exists) {
                            lnk.relink(cand);
                        }
                    }
                    if (lnk.status === LinkStatus.LINK_OUT_OF_DATE) {
                        lnk.update();
                    }
                    if (lnk.status === LinkStatus.NORMAL) {
                        lnk.unlink();
                    }
                } catch (_) {}
            }
        }
        doc.save(outIndd);
        doc.exportFile(ExportFormat.PDF_TYPE, outPdf);
        // Keep the generated IDML package untouched for structural QA and as a
        // fallback only if native INDD generation fails. InDesign normalizes
        // resources and master spreads when exporting IDML, which is not the
        // package that was actually supplied to the application.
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
