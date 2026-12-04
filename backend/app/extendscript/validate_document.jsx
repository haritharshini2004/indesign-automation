// ExtendScript: Comprehensive InDesign DOM inspection & optional PDF export for 10-module validation.
#include "_json_shim.jsxinc"
var __scriptArgs = arguments;
(function (arguments) {
    if (arguments.length < 2) return;
    var docPath = File(arguments[0]);
    var outJsonPath = File(arguments[1]);
    var outPdfPath = arguments.length >= 3 && arguments[2] ? File(arguments[2]) : null;

    var prevUI = app.scriptPreferences.userInteractionLevel;
    app.scriptPreferences.userInteractionLevel = UserInteractionLevels.NEVER_INTERACT;
    try {
        var doc = app.open(docPath, false);
        var dp = doc.documentPreferences;
        var mp = doc.pages.length > 0 ? doc.pages[0].marginPreferences : null;
        var vp = doc.viewPreferences;
        var md = doc.metadataPreferences;

        // Styles (Module 3 & 9)
        var pStyles = [];
        for (var i = 0; i < doc.allParagraphStyles.length; i++) {
            var ps = doc.allParagraphStyles[i];
            if (ps.name.indexOf("[No paragraph style]") !== -1) continue;
            var fam = "";
            try { fam = ps.appliedFont ? String(ps.appliedFont.fontFamily || ps.appliedFont.name || "") : ""; } catch (_) {}
            pStyles.push({
                name: String(ps.name),
                font_family: fam,
                font_style: String(ps.fontStyle || ""),
                point_size: Number(ps.pointSize) || 0,
                leading: typeof ps.leading === "number" ? Number(ps.leading) : 0,
                space_before: Number(ps.spaceBefore) || 0,
                space_after: Number(ps.spaceAfter) || 0
            });
        }

        var cStyles = [];
        for (var c = 0; c < doc.allCharacterStyles.length; c++) {
            var cs = doc.allCharacterStyles[c];
            if (cs.name.indexOf("[None]") !== -1) continue;
            cStyles.push(String(cs.name));
        }

        var tStyles = [];
        for (var t = 0; t < doc.allTableStyles.length; t++) {
            var ts = doc.allTableStyles[t];
            if (ts.name.indexOf("[No table style]") !== -1) continue;
            tStyles.push(String(ts.name));
        }

        var cellStyles = [];
        for (var csIdx = 0; csIdx < doc.allCellStyles.length; csIdx++) {
            var cellSt = doc.allCellStyles[csIdx];
            if (cellSt.name.indexOf("[None]") !== -1) continue;
            cellStyles.push(String(cellSt.name));
        }

        var oStyles = [];
        for (var o = 0; o < doc.allObjectStyles.length; o++) {
            var os = doc.allObjectStyles[o];
            if (os.name.indexOf("[None]") !== -1) continue;
            oStyles.push(String(os.name));
        }

        // Fonts (Module 3 & 9)
        var fonts = [];
        var missingFonts = [];
        for (var f = 0; f < doc.fonts.length; f++) {
            var fn = doc.fonts[f];
            var ff = String(fn.fontFamily || fn.name || "");
            if (ff && fonts.indexOf(ff) === -1) fonts.push(ff);
            try {
                if (fn.status !== FontStatus.INSTALLED) {
                    missingFonts.push(String(fn.name || ff));
                }
            } catch (_) {}
        }

        // Links & Graphics (Module 1 & 6)
        var missingLinks = 0;
        var modifiedLinks = 0;
        var embeddedLinks = 0;
        var linkCount = doc.links.length;
        for (var l = 0; l < linkCount; l++) {
            try {
                var st = doc.links[l].status;
                if (st === LinkStatus.LINK_MISSING) missingLinks++;
                else if (st === LinkStatus.LINK_OUT_OF_DATE) modifiedLinks++;
                else if (st === LinkStatus.LINK_EMBEDDED) embeddedLinks++;
            } catch (_) {}
        }

        var graphics = [];
        try {
            for (var g = 0; g < doc.allGraphics.length; g++) {
                var gr = doc.allGraphics[g];
                var ppi = [];
                try { ppi = gr.effectivePpi; } catch (_) {}
                var hScale = 100;
                var vScale = 100;
                try { hScale = Number(gr.horizontalScale) || 100; vScale = Number(gr.verticalScale) || 100; } catch (_) {}
                var linkName = "";
                try { if (gr.itemLink) linkName = String(gr.itemLink.name || ""); } catch (_) {}
                var altText = "";
                try {
                    if (gr.parent && gr.parent.objectExportOptions) {
                        altText = String(gr.parent.objectExportOptions.altText() || "");
                    }
                } catch (_) {}
                graphics.push({
                    name: linkName,
                    effective_ppi: ppi,
                    h_scale: hScale,
                    v_scale: vScale,
                    has_alt_text: altText.length > 0
                });
            }
        } catch (_) {}

        // Text frames, geometry, threading (Module 4 & 5)
        var pw = Number(dp.pageWidth);
        var ph = Number(dp.pageHeight);
        var emptyFrames = 0;
        var threadedFrames = 0;
        var offPageFrames = 0;
        var overlappingFrames = 0;
        var emptyFramePages = [];
        var offPageFramePages = [];
        var overlappingFramePages = [];
        var oversetPages = [];
        var pageMasterAssignments = [];

        for (var pIdx = 0; pIdx < doc.pages.length; pIdx++) {
            var pg = doc.pages[pIdx];
            var pNum = pIdx + 1;
            var mName = "";
            try { mName = pg.appliedMaster ? String(pg.appliedMaster.name) : ""; } catch (_) {}
            pageMasterAssignments.push({ page: pNum, master: mName });
            var tfBoxes = [];
            for (var tfIdx = 0; tfIdx < pg.textFrames.length; tfIdx++) {
                var tf = pg.textFrames[tfIdx];
                try {
                    if (tf.overflows && oversetPages.indexOf(pNum) === -1) oversetPages.push(pNum);
                } catch (_) {}
                try {
                    if (String(tf.contents || "").replace(/\s+/g, "").length === 0) {
                        emptyFrames++;
                        if (emptyFramePages.indexOf(pNum) === -1) emptyFramePages.push(pNum);
                    }
                } catch (_) {}
                try {
                    if (tf.previousTextFrame !== null || tf.nextTextFrame !== null) threadedFrames++;
                } catch (_) {}
                try {
                    var gb = tf.geometricBounds; // [y1, x1, y2, x2]
                    var by0 = Number(gb[0]), bx0 = Number(gb[1]), by1 = Number(gb[2]), bx1 = Number(gb[3]);
                    if (bx0 < -2 || by0 < -2 || bx1 > pw + 2 || by1 > ph + 2) {
                        offPageFrames++;
                        if (offPageFramePages.indexOf(pNum) === -1) offPageFramePages.push(pNum);
                    }
                    for (var b = 0; b < tfBoxes.length; b++) {
                        var pb = tfBoxes[b];
                        if (!(bx1 <= pb[0] + 1 || bx0 >= pb[2] - 1 || by1 <= pb[1] + 1 || by0 >= pb[3] - 1)) {
                            overlappingFrames++;
                            if (overlappingFramePages.indexOf(pNum) === -1) overlappingFramePages.push(pNum);
                        }
                    }
                    tfBoxes.push([bx0, by0, bx1, by1]);
                } catch (_) {}
            }
        }

        // Stories, paragraphs, overrides, tables (Module 2, 3, 5, 7, 9)
        var oversetFrames = 0;
        var normalStyleUses = 0;
        var localOverridesCount = 0;
        var tableDetails = [];
        var paragraphs = [];
        var storyTexts = [];

        for (var s = 0; s < doc.stories.length; s++) {
            var stObj = doc.stories[s];
            try { if (stObj.overflows) oversetFrames++; } catch (_) {}
            try {
                var txt = String(stObj.contents || "");
                if (txt) storyTexts.push(txt);
            } catch (_) {}
            try {
                for (var pr = 0; pr < stObj.paragraphs.length && paragraphs.length < 1500; pr++) {
                    var para = stObj.paragraphs[pr];
                    var pTxt = String(para.contents || "").replace(/[\r\n]+/g, " ").trim();
                    var apsName = "";
                    try { apsName = para.appliedParagraphStyle ? String(para.appliedParagraphStyle.name) : ""; } catch (_) {}
                    if (apsName.indexOf("NormalParagraphStyle") !== -1 || apsName.indexOf("[Basic Paragraph]") !== -1) {
                        normalStyleUses++;
                    }
                    try { if (para.styleOverridden) localOverridesCount++; } catch (_) {}
                    if (pTxt) {
                        paragraphs.push({ text: pTxt.slice(0, 500), style: apsName });
                    }
                }
            } catch (_) {}
            try {
                for (var tb = 0; tb < stObj.tables.length; tb++) {
                    var tbl = stObj.tables[tb];
                    var tblStyle = "";
                    try { tblStyle = tbl.appliedTableStyle ? String(tbl.appliedTableStyle.name) : ""; } catch (_) {}
                    var cellTexts = [];
                    var maxCells = Math.min(tbl.cells.length, 200);
                    for (var cl = 0; cl < maxCells; cl++) {
                        try {
                            var ct = String(tbl.cells[cl].contents || "").replace(/[\r\n]+/g, " ").trim();
                            if (ct) cellTexts.push(ct.slice(0, 200));
                        } catch (_) {}
                    }
                    tableDetails.push({
                        rows: Number(tbl.rows.length),
                        columns: Number(tbl.columns.length),
                        header_rows: Number(tbl.headerRowCount) || 0,
                        cell_count: Number(tbl.cells.length),
                        table_style: tblStyle,
                        cell_texts: cellTexts
                    });
                }
            } catch (_) {}
        }

        var masters = [];
        for (var m = 0; m < doc.masterSpreads.length; m++) {
            masters.push(String(doc.masterSpreads[m].name));
        }

        var swatches = [];
        for (var sw = 0; sw < doc.swatches.length; sw++) {
            swatches.push(String(doc.swatches[sw].name));
        }

        if (outPdfPath !== null) {
            try {
                var preset = app.pdfExportPresets.itemByName("[High Quality Print]");
                if (preset.isValid) {
                    doc.exportFile(ExportFormat.PDF_TYPE, outPdfPath, false, preset);
                } else {
                    doc.exportFile(ExportFormat.PDF_TYPE, outPdfPath, false);
                }
            } catch (_) {}
        }

        var result = {
            source_filename: docPath.name,
            opened_cleanly: true,
            recovered: Boolean(doc.recovered),
            page_count: doc.pages.length,
            page_width_pt: pw,
            page_height_pt: ph,
            facing_pages: Boolean(dp.facingPages),
            orientation: String(dp.pageOrientation),
            bleed: {
                top: Number(dp.documentBleedTopOffset) || 0,
                bottom: Number(dp.documentBleedBottomOffset) || 0,
                left: Number(dp.documentBleedInsideOrLeftOffset) || 0,
                right: Number(dp.documentBleedOutsideOrRightOffset) || 0
            },
            slug: {
                top: Number(dp.slugTopOffset) || 0,
                bottom: Number(dp.slugBottomOffset) || 0,
                left: Number(dp.slugInsideOrLeftOffset) || 0,
                right: Number(dp.slugOutsideOrRightOffset) || 0
            },
            margins: mp ? {
                top: Number(mp.top),
                bottom: Number(mp.bottom),
                left: Number(mp.left),
                right: Number(mp.right),
                column_count: Number(mp.columnCount) || 1,
                column_gutter: Number(mp.columnGutter) || 12.0
            } : null,
            paragraph_styles: pStyles,
            character_styles: cStyles,
            table_styles: tStyles,
            cell_styles: cellStyles,
            object_styles: oStyles,
            fonts: fonts,
            missing_fonts: missingFonts,
            swatches: swatches,
            master_spreads: masters,
            page_masters: pageMasterAssignments,
            link_count: linkCount,
            missing_links: missingLinks,
            modified_links: modifiedLinks,
            embedded_links: embeddedLinks,
            graphics: graphics,
            image_count: graphics.length,
            overset_frames: oversetFrames,
            overset_pages: oversetPages,
            empty_frames: emptyFrames,
            empty_frame_pages: emptyFramePages,
            threaded_frames: threadedFrames,
            off_page_frames: offPageFrames,
            off_page_frame_pages: offPageFramePages,
            overlapping_frames: overlappingFrames,
            overlapping_frame_pages: overlappingFramePages,
            normal_style_uses: normalStyleUses,
            local_overrides_count: localOverridesCount,
            tables: tableDetails,
            table_count: tableDetails.length,
            cell_count: (function () { var cSum = 0; for (var k = 0; k < tableDetails.length; k++) cSum += tableDetails[k].cell_count; return cSum; })(),
            paragraphs: paragraphs,
            story_text: storyTexts.join(" ").slice(0, 600000),
            metadata: {
                title: String(md.documentTitle || ""),
                author: String(md.author || ""),
                description: String(md.description || ""),
                keywords: md.keywords ? md.keywords.join(", ") : "",
                units_h: String(vp.horizontalMeasurementUnits || ""),
                units_v: String(vp.verticalMeasurementUnits || ""),
                cmyk_profile: String(doc.cmykProfile || ""),
                rgb_profile: String(doc.rgbProfile || "")
            },
            exported_pdf_created: outPdfPath !== null && outPdfPath.exists
        };

        outJsonPath.encoding = "UTF-8";
        outJsonPath.open("w");
        outJsonPath.write(JSON.stringify(result));
        outJsonPath.close();
        doc.close(SaveOptions.NO);
    } finally {
        app.scriptPreferences.userInteractionLevel = prevUI;
    }
})(__scriptArgs);
