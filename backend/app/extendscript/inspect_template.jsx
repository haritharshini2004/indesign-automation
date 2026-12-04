// ExtendScript: Inspect an Adobe InDesign template (.indt / .indd) and emit TemplateSpec JSON.
#include "_json_shim.jsxinc"
var __scriptArgs = arguments;
(function (arguments) {
    if (arguments.length < 2) return;
    var templatePath = File(arguments[0]);
    var outJsonPath = File(arguments[1]);

    var prevUI = app.scriptPreferences.userInteractionLevel;
    app.scriptPreferences.userInteractionLevel = UserInteractionLevels.NEVER_INTERACT;
    try {
        var doc = app.open(templatePath, false);
        var dp = doc.documentPreferences;
        var mp = doc.pages[0].marginPreferences;

        var pStyles = [];
        var allPS = doc.allParagraphStyles;
        for (var i = 0; i < allPS.length; i++) {
            var ps = allPS[i];
            if (ps.name.indexOf("[No paragraph style]") !== -1) continue;
            var fontFam = "Times New Roman";
            try {
                if (ps.appliedFont && ps.appliedFont.fontFamily) fontFam = String(ps.appliedFont.fontFamily);
            } catch (_) {}
            pStyles.push({
                self_id: "ParagraphStyle/" + ps.name,
                name: ps.name,
                font_family: fontFam,
                font_style: String(ps.fontStyle || "Regular"),
                point_size: Number(ps.pointSize) || 11.0,
                space_before: Number(ps.spaceBefore) || 0.0,
                space_after: Number(ps.spaceAfter) || 6.0
            });
        }

        var tStyles = [];
        var allTS = doc.allTableStyles;
        for (var t = 0; t < allTS.length; t++) {
            if (allTS[t].name.indexOf("[No table style]") !== -1) continue;
            tStyles.push({ self_id: "TableStyle/" + allTS[t].name, name: allTS[t].name });
        }

        var fonts = [];
        for (var f = 0; f < doc.fonts.length; f++) {
            var ff = String(doc.fonts[f].fontFamily || "");
            if (ff && fonts.indexOf(ff) === -1) fonts.push(ff);
        }

        var masters = [];
        for (var m = 0; m < doc.masterSpreads.length; m++) {
            masters.push({ self_id: "MasterSpread/" + doc.masterSpreads[m].name, name: doc.masterSpreads[m].name });
        }

        var spec = {
            source_filename: templatePath.name,
            source_format: templatePath.name.split(".").pop().toLowerCase(),
            extraction_method: "indesign_extendscript",
            page_width_pt: Number(dp.pageWidth),
            page_height_pt: Number(dp.pageHeight),
            margins: {
                top: Number(mp.top),
                bottom: Number(mp.bottom),
                left: Number(mp.left),
                right: Number(mp.right),
                column_count: Number(mp.columnCount) || 1,
                column_gutter: Number(mp.columnGutter) || 12.0
            },
            paragraph_styles: pStyles,
            table_styles: tStyles,
            fonts: fonts,
            master_spreads: masters,
            warnings: []
        };

        outJsonPath.encoding = "UTF-8";
        outJsonPath.open("w");
        outJsonPath.write(JSON.stringify(spec));
        outJsonPath.close();
        doc.close(SaveOptions.NO);
    } finally {
        app.scriptPreferences.userInteractionLevel = prevUI;
    }
})(__scriptArgs);
