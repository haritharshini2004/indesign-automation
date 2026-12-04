// ExtendScript: Reconstruct PDF content into native InDesign objects on a copy of the .indd template at PDF positions.
#include "_json_shim.jsxinc"
var __scriptArgs = arguments;
(function (arguments) {
    if (arguments.length < 5) return;
    var templatePath = File(arguments[0]);
    var payloadPath = File(arguments[1]);
    var outIndd = File(arguments[2]);
    var outIdml = File(arguments[3]);
    var outPdf = File(arguments[4]);

    payloadPath.encoding = "UTF-8";
    payloadPath.open("r");
    var payload = JSON.parse(payloadPath.read());
    payloadPath.close();

    var styleLookup = payload.style_map || {};

    function findParagraphStyle(doc, styleName) {
        if (!styleName) return null;
        var allPS = doc.allParagraphStyles;
        for (var i = 0; i < allPS.length; i++) {
            if (allPS[i].name === styleName) return allPS[i];
        }
        return null;
    }

    function bboxToBounds(bbox, mp, dp) {
        if (bbox && bbox.x0 !== undefined && bbox.y0 !== undefined && bbox.x1 !== undefined && bbox.y1 !== undefined) {
            var y0 = Math.max(0, Number(bbox.y0));
            var x0 = Math.max(0, Number(bbox.x0));
            var y1 = Math.max(y0 + 14, Number(bbox.y1) + 4);
            var x1 = Math.max(x0 + 24, Number(bbox.x1) + 4);
            return [y0, x0, y1, x1];
        }
        return [mp.top, mp.left, dp.pageHeight - mp.bottom, dp.pageWidth - mp.right];
    }

    var prevUI = app.scriptPreferences.userInteractionLevel;
    app.scriptPreferences.userInteractionLevel = UserInteractionLevels.NEVER_INTERACT;
    try {
        // Work on a copy of the .indd template without modifying the template file
        var tplCopy = File(outIndd.fsName + ".tpl_copy.indd");
        templatePath.copy(tplCopy);
        var doc = app.open(tplCopy, false);
        var pages = payload.pages || [];

        for (var p = 0; p < pages.length; p++) {
            var page = (p < doc.pages.length) ? doc.pages[p] : doc.pages.add(LocationOptions.AT_END);
            var mp = page.marginPreferences;
            var dp = doc.documentPreferences;

            var blocks = pages[p].blocks || [];
            for (var b = 0; b < blocks.length; b++) {
                var blk = blocks[b];
                var bounds = bboxToBounds(blk.bbox, mp, dp);

                if (blk.role === "image" && blk.image && blk.image.file_path) {
                    var rect = page.rectangles.add({ geometricBounds: bounds });
                    rect.place(File(blk.image.file_path));
                    rect.fit(FitOptions.PROPORTIONALLY);
                } else if (blk.role === "table" && blk.table) {
                    var tblData = blk.table;
                    var tblFrame = page.textFrames.add({ geometricBounds: bounds });
                    var ipTbl = tblFrame.insertionPoints[-1];
                    var nativeTbl = ipTbl.tables.add({
                        bodyRowCount: Math.max(1, tblData.rows - 1),
                        headerRowCount: 1,
                        columnCount: Math.max(1, tblData.cols)
                    });
                    var cells = tblData.cells || [];
                    for (var c = 0; c < cells.length; c++) {
                        var cell = cells[c];
                        if (cell.row < nativeTbl.rows.length && cell.col < nativeTbl.columns.length) {
                            nativeTbl.rows[cell.row].cells[cell.col].contents = String(cell.text || "");
                        }
                    }
                } else if (blk.text) {
                    var tf = page.textFrames.add({ geometricBounds: bounds });
                    tf.insertionPoints[-1].contents = blk.text;
                    var targetStyleName = styleLookup[blk.block_id];
                    var matchedPS = findParagraphStyle(doc, targetStyleName);
                    if (matchedPS !== null) {
                        try {
                            tf.paragraphs[0].appliedParagraphStyle = matchedPS;
                            tf.paragraphs[0].clearOverrides(OverrideType.ALL);
                        } catch (_) {}
                    }
                }
            }
        }

        // Clear document metadata before saving
        try {
            doc.metadataPreferences.author = "";
            doc.metadataPreferences.copyrightInfoURL = "";
            doc.metadataPreferences.description = "";
            doc.metadataPreferences.documentTitle = "";
            doc.metadataPreferences.keywords = [];
        } catch (_) {}

        doc.save(outIndd);
        if (!outIdml.exists) {
            doc.exportFile(ExportFormat.INDESIGN_MARKUP, outIdml);
        }
        doc.exportFile(ExportFormat.PDF_TYPE, outPdf);
        doc.close(SaveOptions.NO);
        if (tplCopy.exists) tplCopy.remove();
    } catch (e) {
        var ef = File(outIndd.fsName + ".error.txt");
        ef.encoding = "UTF-8"; ef.open("w");
        ef.write(String(e) + (e.line ? " (line " + e.line + ")" : ""));
        ef.close();
        try { if (typeof doc !== "undefined" && doc && doc.isValid) doc.close(SaveOptions.NO); } catch (_) {}
    } finally {
        app.scriptPreferences.userInteractionLevel = prevUI;
    }
})(__scriptArgs);
