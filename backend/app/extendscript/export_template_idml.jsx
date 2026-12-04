// ExtendScript: Export a clean .idml copy from an .indd/.indt template without modifying it.
(function () {
    if (arguments.length < 2) return;
    var templatePath = File(arguments[0]);
    var outIdmlPath = File(arguments[1]);

    var prevUI = app.scriptPreferences.userInteractionLevel;
    app.scriptPreferences.userInteractionLevel = UserInteractionLevels.NEVER_INTERACT;
    try {
        var doc = app.open(templatePath, false);
        doc.exportFile(ExportFormat.INDESIGN_MARKUP, outIdmlPath);
        doc.close(SaveOptions.NO);
    } finally {
        app.scriptPreferences.userInteractionLevel = prevUI;
    }
})();
