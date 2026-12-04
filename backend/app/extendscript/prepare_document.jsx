// ExtendScript: Remediate an output .indd against a template .indd/.indt and save a clean .indd.
#include "_json_shim.jsxinc"
var __scriptArgs = arguments;
(function (arguments) {
    if (arguments.length < 3) return;
    var templatePath = File(arguments[0]);
    var outputPath = File(arguments[1]);
    var preparedOutPath = File(arguments[2]);

    var prevUI = app.scriptPreferences.userInteractionLevel;
    app.scriptPreferences.userInteractionLevel = UserInteractionLevels.NEVER_INTERACT;
    try {
        var doc = app.open(outputPath, false);

        // 1. Import all template styles & swatches, overwriting clashes
        try {
            doc.importStyles(ImportFormat.TEXT_STYLES_FORMAT, templatePath, GlobalClashResolutionStrategy.LOAD_ALL_WITH_OVERWRITE);
            doc.importStyles(ImportFormat.TABLE_AND_CELL_STYLES_FORMAT, templatePath, GlobalClashResolutionStrategy.LOAD_ALL_WITH_OVERWRITE);
            doc.importStyles(ImportFormat.OBJECT_STYLES_FORMAT, templatePath, GlobalClashResolutionStrategy.LOAD_ALL_WITH_OVERWRITE);
        } catch (_) {}

        // 2. Find primary body paragraph style from template
        var bodyStyle = null;
        for (var i = 0; i < doc.allParagraphStyles.length; i++) {
            var ps = doc.allParagraphStyles[i];
            var low = ps.name.toLowerCase();
            if (low.indexOf("body") !== -1 || low.indexOf("text") !== -1 || low === "paragraph") {
                bodyStyle = ps;
                break;
            }
        }
        if (bodyStyle === null) {
            for (var j = 0; j < doc.allParagraphStyles.length; j++) {
                var n = doc.allParagraphStyles[j].name;
                if (n.indexOf("[") === -1 && n.indexOf("NormalParagraphStyle") === -1) {
                    bodyStyle = doc.allParagraphStyles[j];
                    break;
                }
            }
        }

        // 3. Clear local overrides & remap NormalParagraphStyle / [Basic Paragraph]
        for (var s = 0; s < doc.stories.length; s++) {
            var st = doc.stories[s];
            for (var p = 0; p < st.paragraphs.length; p++) {
                var para = st.paragraphs[p];
                try {
                    var apsName = para.appliedParagraphStyle ? para.appliedParagraphStyle.name : "";
                    if (bodyStyle !== null && (apsName.indexOf("NormalParagraphStyle") !== -1 || apsName.indexOf("[Basic Paragraph]") !== -1)) {
                        para.appliedParagraphStyle = bodyStyle;
                    }
                    para.clearOverrides(OverrideType.ALL);
                } catch (_) {}
            }
        }

        // 4. Remove empty text frames & expand overset text frames slightly
        var pw = Number(doc.documentPreferences.pageWidth);
        var ph = Number(doc.documentPreferences.pageHeight);
        for (var pgIdx = 0; pgIdx < doc.pages.length; pgIdx++) {
            var pg = doc.pages[pgIdx];
            for (var tfIdx = pg.textFrames.length - 1; tfIdx >= 0; tfIdx--) {
                var tf = pg.textFrames[tfIdx];
                try {
                    if (String(tf.contents || "").replace(/\s+/g, "").length === 0 && tf.previousTextFrame === null && tf.nextTextFrame === null) {
                        tf.remove();
                        continue;
                    }
                    if (tf.overflows) {
                        var gb = tf.geometricBounds;
                        var newBottom = Math.min(ph - 12, Number(gb[2]) + 36);
                        tf.geometricBounds = [gb[0], gb[1], newBottom, gb[3]];
                    }
                } catch (_) {}
            }
        }

        doc.save(preparedOutPath);
        doc.close(SaveOptions.NO);
    } finally {
        app.scriptPreferences.userInteractionLevel = prevUI;
    }
})(__scriptArgs);
