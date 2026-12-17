package report

import (
	"archive/zip"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/xuri/excelize/v2"

	"pytorch-cicd-analysis/internal/models"
)

type TestCaseInfo struct {
	NodeID  string
	Status  string
	Message string
}

type Input struct {
	RunID       int64
	Cases       []*models.TestCase
	FileResults []*models.TestFileResult
	Skipped     []*models.SkippedCase
	// SummaryTemplate 为运行时 Obtain 的 summary 模板（Google Sheets 实时下载结果）。
	// 为 nil 时回退到从 confFS 加载本地 _summary_template_data.json。
	SummaryTemplate *SummaryTemplate
	// ComparisonPrecollect 为文件级预收集对比数（公共/仅CPU/仅NPU），
	// 来自采集制品 {分类}_cases_by_file.jsonl 动态统计。
	ComparisonPrecollect map[string]models.FileComparisonCounts
	// UpstreamConfDir 为上游黑名单 conf 目录（可选），
	// 含 dtype_unsupported/hardware_unsupported/temporary_skiped_grouped/platform_passed_diff 4 个 JSON。
	// 用于统计黑名单总规模（nodeid 总数），参与 TotalCases 计算。
	UpstreamConfDir string
}

// reportContext 一次报告生成的分类上下文。fileMap/sheetMap 为有效映射
// （EffectiveMaps：仅 FileResults 文件享有模板分类，对齐 Python 从 all_files
// sheet 回读的语义），comparisonPrecollect 为采集制品统计的预收集数。
type reportContext struct {
	fileMap                FileMap
	sheetMap               map[string]string
	comparisonPrecollect map[string]models.FileComparisonCounts
	apiATen                []string
	ops                    []string
	unsupported            *UnsupportedConfig
}

type ReportResult struct {
	ZipPath   string
	FileCount int
	TotalSize int64
	// 汇总指标（供 nightly workflow step summary 展示，层级分解）
	TotalCases  int // 用例总量 = len(Cases) + BlacklistTotal
	BlacklistTotal int // 黑名单总规模 = 上游 4 个 conf JSON 的 nodeid 总数（38,987）
	BlacklistHit int // 本次命中 = len(in.Skipped)（skipped_cases.json，黑名单总规模的子集）
	SndCases    int // ShouldNotDo 文件全部用例（文件级排除，不看护）
	SndSkipped  int // ShouldNotDo 文件里被黑名单跳过的
	RuntimeSkipped     int // 运行状态 skipped 全部（黑名单 + skipIf/Unless，含 ShouldNotDo 文件）
	RuntimeSkippedExclSnd int // 运行状态 skipped 排除 ShouldNotDo 文件的
	WatchCases  int // 剩余看护 = normalFiles 里 status != skipped 的
	WatchPassed int // 看护成功 = WatchCases 里 status == "passed" 的
	WatchFailed int // 看护失败 = WatchCases 里 status != "passed" 的（failed/error）
}

const (
	opsName              = "disabled_ops.json"
	apiATenName          = "disabled_api_aten.json"
	summaryTemplateName  = "_summary_template_data.json"
	categoriesConfigName = "failed_categories.json"
	unsupportedName      = "unsupported_log.json"
)

// countKV 保序计数（首现顺序 + 计数），供 markdown 稳定排序使用。
type countKV struct {
	Name  string
	Count int
}

// fileGroup 按插入序（=Python os.listdir sorted 的 zip 遍历序）分组的文件用例。
type fileGroup struct {
	path  string
	cases []TestCaseInfo
}

// GenerateReports 生成社区解耦进展报告（对齐 /tmp/20260909 python 流水线），
// 产物：all_testcases.xlsx（含[黑名单跳过]sheet）、failed_testcases.xlsx、
// summary_report.xlsx、all_testcases_report.md、disabled_testcases.json、running_skiped_testcases.json。
func GenerateReports(in Input, outDir string, confFS fs.FS) (*ReportResult, error) {
	timestamp := time.Now().Format("20060102-150405")
	workDir := filepath.Join(outDir, fmt.Sprintf("%d-%s", in.RunID, timestamp))
	os.MkdirAll(workDir, 0755)

	var cat *Categorizer
	var err error
	if confFS != nil {
		cat, err = NewCategorizer(confFS, categoriesConfigName)
	} else {
		cat, err = NewCategorizer(os.DirFS("."), categoriesConfigName)
	}
	if err != nil {
		return nil, fmt.Errorf("load categories: %w", err)
	}

	var unsupportedCfg *UnsupportedConfig
	if confFS != nil {
		unsupportedCfg, _ = LoadUnsupportedConfig(confFS, unsupportedName)
	} else {
		unsupportedCfg, _ = LoadUnsupportedConfig(os.DirFS("."), unsupportedName)
	}

	var ops []string
	if confFS != nil {
		ops, _ = LoadOpsFS(confFS, opsName)
	}

	var apiATen []string
	if confFS != nil {
		apiATen, _ = LoadAPIATenFS(confFS, apiATenName)
	}

	// summary 模板：优先使用运行时下载的 Google 模板（in.SummaryTemplate），
	// 未提供时回退到本地 _summary_template_data.json（测试/离线场景）。
	summaryTemplate := in.SummaryTemplate
	if summaryTemplate == nil {
		if confFS != nil {
			summaryTemplate, err = LoadSummaryTemplateFS(confFS, summaryTemplateName)
		} else {
			summaryTemplate, err = LoadSummaryTemplateFS(os.DirFS("."), summaryTemplateName)
		}
		if err != nil {
			return nil, fmt.Errorf("load summary template: %w", err)
		}
	}

	// 有效映射：all_files 语义（FileResults 文件 × 模板分类，其余 Other）
	effFileMap, effSheetMap := EffectiveMaps(summaryTemplate, in.FileResults)
	ctx := &reportContext{
		fileMap:                effFileMap,
		sheetMap:               effSheetMap,
		comparisonPrecollect: in.ComparisonPrecollect,
		apiATen:                apiATen,
		ops:                    ops,
		unsupported:            unsupportedCfg,
	}

	orderedFiles := buildOrderedFiles(in.Cases)
	shouldNotDo := BuildShouldNotDoSet(summaryTemplate)
	normalFiles, sndFiles := partitionShouldNotDo(orderedFiles, shouldNotDo)
	normalSkipped, sndSkipped := partitionSkippedSND(in.Skipped, shouldNotDo)

	outputFiles := make([]string, 0, 7)

	f1 := filepath.Join(workDir, "all_testcases.xlsx")
	if err := writeAllTestcases(f1, normalFiles, ctx, in.FileResults, normalSkipped); err != nil {
		return nil, fmt.Errorf("all_testcases: %w", err)
	}
	outputFiles = append(outputFiles, f1)

	f2 := filepath.Join(workDir, "failed_testcases.xlsx")
	failedCatCounts, err := writeFailedTestcases(f2, normalFiles, ctx, cat)
	if err != nil {
		return nil, fmt.Errorf("failed_testcases: %w", err)
	}
	outputFiles = append(outputFiles, f2)

	// ShouldNotDo（Priority 为 "Should Not Do"）文件的用例单独输出
	f3 := filepath.Join(workDir, "ShouldNotDo_TestCases.xlsx")
	if err := writeShouldNotDoTestcases(f3, sndFiles, sndSkipped, ctx); err != nil {
		return nil, fmt.Errorf("should-not-do testcases: %w", err)
	}
	outputFiles = append(outputFiles, f3)

	f4 := filepath.Join(workDir, "summary_report.xlsx")
	if err := writeSummaryReport(f4, summaryTemplate); err != nil {
		return nil, fmt.Errorf("summary_report: %w", err)
	}
	outputFiles = append(outputFiles, f4)

	f5 := filepath.Join(workDir, "all_testcases_report.md")
	if err := writeMarkdownReport(f5, normalFiles, ctx, failedCatCounts, normalSkipped, sndFiles, sndSkipped); err != nil {
		return nil, fmt.Errorf("markdown: %w", err)
	}
	outputFiles = append(outputFiles, f5)

	// 黑名单 JSON 产物（对齐 python Step4/5/5.5：DB skipped + 从 all_testcases 增量补充不支持/运行时跳过用例）
	f6 := filepath.Join(workDir, "disabled_testcases.json")
	f7 := filepath.Join(workDir, "running_skiped_testcases.json")
	if err := writeBlacklistJSONs(f6, f7, orderedFiles, ctx, in.Skipped); err != nil {
		return nil, fmt.Errorf("blacklist json: %w", err)
	}
	outputFiles = append(outputFiles, f6, f7)

	zipPath := filepath.Join(workDir, "report.zip")
	totalSize, err := zipFiles(zipPath, outputFiles)
	if err != nil {
		return nil, fmt.Errorf("zip: %w", err)
	}

	// ---- 汇总指标（层级分解）----
	// BlacklistTotal：上游黑名单 conf 4 个 JSON 的 nodeid 总数
	var blacklistTotal int
	var blacklistNodeIDs map[string]struct{} // 黑名单 nodeid 集合，用于和 Cases 去重
	if in.UpstreamConfDir != "" {
		blacklistTotal, blacklistNodeIDs = countUpstreamConfNodeidsWithSet(in.UpstreamConfDir)
	} else {
		blacklistNodeIDs = map[string]struct{}{}
	}

	// BlacklistHit：本次 nightly run 里实际命中黑名单的 nodeid
	blacklistHit := len(in.Skipped)

	// TotalCases = Cases ∪ Blacklist 的并集（去重）
	// 上游可能用 -k not disabled 把部分黑名单 nodeid 从 pytest 列表排除，
	// 但也可能有漏网的——所以用并集而非简单相加
	caseSet := map[string]struct{}{}
	for _, c := range in.Cases {
		caseSet[c.NodeID] = struct{}{}
	}
	for nid := range blacklistNodeIDs {
		caseSet[nid] = struct{}{}
	}
	totalCases := len(caseSet)

	// ShouldNotDo 文件的用例数
	var sndCases int
	for _, fg := range sndFiles {
		sndCases += len(fg.cases)
	}
	sndSkippedCount := len(sndSkipped)

	// RuntimeSkipped：Cases 里 status=="skipped" 的全部
	var runtimeSkipped int
	for _, c := range in.Cases {
		if c.Status == "skipped" {
			runtimeSkipped++
		}
	}

	// RuntimeSkippedExclSnd：排除 ShouldNotDo 文件里的 skipped
	// （不能简单 RuntimeSkipped - SndSkippedCount，因为 SndSkippedCount 只算黑名单跳过，
	//   ShouldNotDo 文件里还有 skipIf/Unless 导致的 skipped）
	var sndRuntimeSkipped int
	for _, fg := range sndFiles {
		for _, c := range fg.cases {
			if c.Status == "skipped" {
				sndRuntimeSkipped++
			}
		}
	}
	runtimeSkippedExclSnd := runtimeSkipped - sndRuntimeSkipped

	// Watch：normalFiles 里 status != "skipped" 的，再拆 passed vs failed/error
	var watchCases, watchPassed, watchFailed int
	for _, fg := range normalFiles {
		for _, c := range fg.cases {
			if c.Status == "skipped" {
				continue
			}
			watchCases++
			if c.Status == "passed" {
				watchPassed++
			} else {
				watchFailed++
			}
		}
	}

	return &ReportResult{
		ZipPath:                zipPath,
		FileCount:              len(outputFiles),
		TotalSize:              totalSize,
		TotalCases:             totalCases,
		BlacklistTotal:         blacklistTotal,
		BlacklistHit:           blacklistHit,
		SndCases:               sndCases,
		SndSkipped:             sndSkippedCount,
		RuntimeSkipped:         runtimeSkipped,
		RuntimeSkippedExclSnd:  runtimeSkippedExclSnd,
		WatchCases:             watchCases,
		WatchPassed:            watchPassed,
		WatchFailed:            watchFailed,
	}, nil
}

// upstreamConfEntry 上游黑名单 conf JSON 的单条 entry 结构（简化版，只取 nodeids）。
type upstreamConfEntry struct {
	Log     []string                 `json:"log"`
	Category string                   `json:"category"`
	NodeIDs map[string]any           `json:"nodeids"`
}

// countUpstreamConfNodeidsWithSet 从上游 conf 目录读取 4 个 JSON 文件，
// 返回 (nodeid 总数, nodeid 集合)。
func countUpstreamConfNodeidsWithSet(dir string) (int, map[string]struct{}) {
	files := []string{
		"dtype_unsupported_testcases.json",
		"hardware_unsupported_testcases.json",
		"temporary_skiped_grouped.json",
		"platform_passed_diff.json",
	}
	set := map[string]struct{}{}
	for _, fname := range files {
		path := filepath.Join(dir, fname)
		data, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		var entries []upstreamConfEntry
		if err := json.Unmarshal(data, &entries); err != nil {
			continue
		}
		for _, e := range entries {
			for nid := range e.NodeIDs {
				set[nid] = struct{}{}
			}
		}
	}
	return len(set), set
}

// buildOrderedFiles 按入参顺序（插入序）对文件首现分组，保持文件内用例顺序。
func buildOrderedFiles(cases []*models.TestCase) []fileGroup {
	var groups []fileGroup
	index := map[string]int{}
	for _, c := range cases {
		fp := c.FilePath
		if fp == "" {
			continue
		}
		msg := c.ErrorMessage
		if msg == "" {
			msg = c.ErrorTraceback
		}
		i, ok := index[fp]
		if !ok {
			i = len(groups)
			index[fp] = i
			groups = append(groups, fileGroup{path: fp})
		}
		groups[i].cases = append(groups[i].cases, TestCaseInfo{
			NodeID:  c.NodeID,
			Status:  c.Status,
			Message: msg,
		})
	}
	return groups
}

type testcaseRec struct {
	classification, specialization, file, nodeid, status, message, firstLine, unsupported, reason string
}

func buildAllRecords(orderedFiles []fileGroup, ctx *reportContext) []testcaseRec {
	var records []testcaseRec
	for _, fg := range orderedFiles {
		fc := classifyFile(ctx.fileMap, fg.path)
		for _, tc := range fg.cases {
			unsupported, reason := classifyCase(tc.Status, tc.Message, ctx.ops, ctx.unsupported)
			firstLine := ""
			if tc.Status == "skipped" {
				firstLine = extractFirstLine(tc.Message)
			}
			message := ""
			switch tc.Status {
			case "failed", "error", "skipped":
				message = tc.Message
			}
			records = append(records, testcaseRec{
				fc.Classification, fc.Specialization, fg.path, tc.NodeID, tc.Status, message, firstLine, unsupported, reason,
			})
		}
	}
	return records
}

var allTestcasesHeaders = []string{"Classification", "Specialization", "File", "nodeid", "执行结果", "报错日志", "skip原生日志首行", "不支持", "不支持原因"}
var allTestcasesWidths = []float64{16, 16, 60, 80, 12, 60, 30, 10, 40}

// sheetOf 返回文件所属拆分 sheet 名（有效映射未命中落 Other，
// 对齐 Python split_by_classification 的 file_to_sheet 查找语义）。
func (ctx *reportContext) sheetOf(path string) string {
	if s, ok := ctx.sheetMap[path]; ok {
		return s
	}
	return "Other"
}

func writeAllTestcases(path string, orderedFiles []fileGroup, ctx *reportContext, fileResults []*models.TestFileResult, skipped []*models.SkippedCase) error {
	f := excelize.NewFile()
	styles := newReportStyles(f)

	records := buildAllRecords(orderedFiles, ctx)

	// Sheet 1: all_files（文件级统计，含 0 用例文件；同文件跨 test_type 取 SUM）
	writeAllFilesSheet(f, styles, fileResults, ctx)

	// Sheet 2: all_testcases（全量用例总表，不合并单元格）
	f.NewSheet("all_testcases")
	writeHeader(f, "all_testcases", allTestcasesHeaders, styles.HeaderFont)
	for i, w := range allTestcasesWidths {
		f.SetColWidth("all_testcases", colLetter(i), colLetter(i), w)
	}
	row := 2
	for _, r := range records {
		writeTestcaseRow(f, "all_testcases", row, r, styles)
		row++
	}
	setGeneratedDimension(f, "all_testcases", len(allTestcasesHeaders)-1, row-1)

	// Sheet 3+: 按 summary 模板 sheet 名拆分（首现顺序，Other 恒最后）；
	// 组内按 (A,B,C) 排序（对齐 Python split_by_classification），joint(A,B) 连续同值合并不合 C
	sheetData := map[string][]testcaseRec{}
	var sheetOrder []string
	hasOther := false
	for _, r := range records {
		sheet := ctx.sheetOf(r.file)
		if sheet == "Other" {
			hasOther = true
		} else if _, ok := sheetData[sheet]; !ok {
			sheetOrder = append(sheetOrder, sheet)
		}
		sheetData[sheet] = append(sheetData[sheet], r)
	}
	if hasOther {
		sheetOrder = append(sheetOrder, "Other")
	}
	for _, sheet := range sheetOrder {
		records := sheetData[sheet]
		if len(records) == 0 {
			continue
		}
		sorted := make([]testcaseRec, len(records))
		copy(sorted, records)
		sort.SliceStable(sorted, func(i, j int) bool {
			if sorted[i].classification != sorted[j].classification {
				return sorted[i].classification < sorted[j].classification
			}
			if sorted[i].specialization != sorted[j].specialization {
				return sorted[i].specialization < sorted[j].specialization
			}
			return sorted[i].file < sorted[j].file
		})
		f.NewSheet(sheet)
		writeHeader(f, sheet, allTestcasesHeaders, styles.HeaderFont)
		for i, w := range allTestcasesWidths {
			f.SetColWidth(sheet, colLetter(i), colLetter(i), w)
		}
		row := 2
		mergeStart := row
		prevCls, prevSpec := sorted[0].classification, sorted[0].specialization
		for _, r := range sorted {
			writeTestcaseRow(f, sheet, row, r, styles)
			if r.classification != prevCls || r.specialization != prevSpec {
				if row-1 > mergeStart {
					f.MergeCell(sheet, cellName(0, mergeStart), cellName(0, row-1))
					f.MergeCell(sheet, cellName(1, mergeStart), cellName(1, row-1))
				}
				mergeStart = row
				prevCls, prevSpec = r.classification, r.specialization
			}
			row++
		}
		if row-1 > mergeStart {
			f.MergeCell(sheet, cellName(0, mergeStart), cellName(0, row-1))
			f.MergeCell(sheet, cellName(1, mergeStart), cellName(1, row-1))
		}
		setGeneratedDimension(f, sheet, len(allTestcasesHeaders)-1, row-1)
	}

	// 最后一个 sheet：[黑名单跳过]（对齐 python Step4：追加进 all_testcases.xlsx）
	writeBlacklistSheet(f, styles, "黑名单跳过", skipped, ctx)

	return f.SaveAs(path)
}

// writeBlacklistSheet 写黑名单跳过 sheet：8 列，A/B 来自有效映射（all_files 语义），
// skip来源按 disabled/running 填色，A/B/C 逐列合并（对齐 python）。
func writeBlacklistSheet(f *excelize.File, styles *ReportStyles, sheetName string, skipped []*models.SkippedCase, ctx *reportContext) {
	headers := []string{"Classification", "Specialization", "File", "nodeid", "skip来源", "skip分类", "skip原因", "issue"}
	widths := []float64{20, 25, 55, 90, 25, 22, 80, 20}

	f.NewSheet(sheetName)
	writeHeader(f, sheetName, headers, styles.HeaderFont)
	for i, w := range widths {
		f.SetColWidth(sheetName, colLetter(i), colLetter(i), w)
	}

	row := 2
	for _, sc := range skipped {
		fc := classifyFile(ctx.fileMap, sc.FilePath)
		category := sc.SkipCategory
		if sc.SkipSource == "running_skiped_testcases.json" && category == "" {
			category = "Running Skiped"
		}
		for col, v := range []string{fc.Classification, fc.Specialization, sc.FilePath, sc.NodeID} {
			cell := cellName(col, row)
			setCellValueSkippingEmpty(f, sheetName, cell, v)
			f.SetCellStyle(sheetName, cell, cell, styles.VCenter)
		}
		sourceCell := cellName(4, row)
		setCellValueSkippingEmpty(f, sheetName, sourceCell, sc.SkipSource)
		if sc.SkipSource == "disabled_testcases.json" {
			f.SetCellStyle(sheetName, sourceCell, sourceCell, styles.BlackSkipFill)
		} else {
			f.SetCellStyle(sheetName, sourceCell, sourceCell, styles.RunningSkipFill)
		}
		setCellValueSkippingEmpty(f, sheetName, cellName(5, row), category)
		f.SetCellStyle(sheetName, cellName(5, row), cellName(5, row), styles.Center)
		setCellValueSkippingEmpty(f, sheetName, cellName(6, row), sc.SkipReason)
		f.SetCellStyle(sheetName, cellName(6, row), cellName(6, row), styles.WrapVCenter)
		setCellValueSkippingEmpty(f, sheetName, cellName(7, row), sc.Issue)
		f.SetCellStyle(sheetName, cellName(7, row), cellName(7, row), styles.Center)
		row++
	}
	setGeneratedDimension(f, sheetName, 7, row-1)
	if row > 3 {
		mergeIdenticalCells(f, sheetName, 2, row-1, []int{0, 1, 2})
	}
}

// setGeneratedDimension 为生成 sheet 写入 dimension（A1:<lastCol><lastRow>）。
// excelize 默认写占位符 A1，openpyxl read_only 消费方会按 dimension 截断行列
// （对齐 openpyxl 自动写出的真实范围）。
func setGeneratedDimension(f *excelize.File, sheet string, lastColIdx, lastRow int) {
	_ = f.SetSheetDimension(sheet, fmt.Sprintf("A1:%s%d", colLetter(lastColIdx), lastRow))
}

// setCellValueSkippingEmpty 仅在值非空时写入单元格（空值只留样式），
// 对齐 openpyxl 行为：空字符串单元格保存后读回 None 而非 ""。
func setCellValueSkippingEmpty(f *excelize.File, sheet, cell, v string) {
	if v != "" {
		f.SetCellValue(sheet, cell, v)
	}
}

func writeTestcaseRow(f *excelize.File, sheet string, row int, r testcaseRec, styles *ReportStyles) {
	vals := []string{r.classification, r.specialization, r.file, r.nodeid, r.status, r.message, r.firstLine, r.unsupported, r.reason}
	for col, v := range vals {
		cell := cellName(col, row)
		setCellValueSkippingEmpty(f, sheet, cell, v)
		f.SetCellStyle(sheet, cell, cell, allTestcaseBaseStyle(styles, col))
	}
	switch r.status {
	case "passed":
		f.SetCellStyle(sheet, cellName(4, row), cellName(4, row), styles.PassedFill)
	case "failed", "error":
		f.SetCellStyle(sheet, cellName(4, row), cellName(4, row), styles.FailedFill)
	case "skipped":
		f.SetCellStyle(sheet, cellName(4, row), cellName(4, row), styles.SkippedFill)
	}
	if r.unsupported == "是" {
		f.SetCellStyle(sheet, cellName(7, row), cellName(7, row), styles.UnsupportedFill)
	}
}

// writeAllFilesSheet 写 all_files sheet：8 列（sheet/Classification/Specialization/
// File/实际运行数量/A3全量-公共用例/A3全量-仅CPU/A3全量-仅NPU），
// 按 (sheet,cls,spec,file) 排序，A/B/C 层级合并（对齐 /tmp/20260909 create_all_files_sheet + merge_hierarchical）。
func writeAllFilesSheet(f *excelize.File, styles *ReportStyles, fileResults []*models.TestFileResult, ctx *reportContext) {
	f.SetSheetName("Sheet1", "all_files")
	headers := []string{"sheet", "Classification", "Specialization", "File", "实际运行数量", "A3全量-公共用例", "A3全量-仅CPU", "A3全量-仅NPU"}
	widths := []float64{16, 16, 16, 60, 16, 14, 12, 12}
	writeHeader(f, "all_files", headers, styles.HeaderFont)
	for i, w := range widths {
		f.SetColWidth("all_files", colLetter(i), colLetter(i), w)
	}

	counts := map[string]int{}
	for _, fr := range fileResults {
		if fr.FilePath == "" {
			continue
		}
		counts[fr.FilePath] += fr.TotalCases
	}

	type fileRec struct {
		sheet, classification, specialization, file string
		num                                         int
		shared, cpuOnly, npuOnly                    int
	}
	recs := make([]fileRec, 0, len(counts))
	for fp, num := range counts {
		fc := classifyFile(ctx.fileMap, fp)
		pc := ctx.comparisonPrecollect[fp]
		recs = append(recs, fileRec{
			sheet: ctx.sheetOf(fp), classification: fc.Classification,
			specialization: fc.Specialization, file: fp, num: num,
			shared: pc.Shared, cpuOnly: pc.CPUOnly, npuOnly: pc.NPUOnly,
		})
	}
	sort.Slice(recs, func(i, j int) bool {
		if recs[i].sheet != recs[j].sheet {
			return recs[i].sheet < recs[j].sheet
		}
		if recs[i].classification != recs[j].classification {
			return recs[i].classification < recs[j].classification
		}
		if recs[i].specialization != recs[j].specialization {
			return recs[i].specialization < recs[j].specialization
		}
		return recs[i].file < recs[j].file
	})

	row := 2
	for _, r := range recs {
		f.SetCellValue("all_files", cellName(0, row), r.sheet)
		f.SetCellStyle("all_files", cellName(0, row), cellName(0, row), styles.VCenter)
		f.SetCellValue("all_files", cellName(1, row), r.classification)
		f.SetCellStyle("all_files", cellName(1, row), cellName(1, row), styles.VCenter)
		f.SetCellValue("all_files", cellName(2, row), r.specialization)
		f.SetCellStyle("all_files", cellName(2, row), cellName(2, row), styles.VCenter)
		f.SetCellValue("all_files", cellName(3, row), r.file)
		f.SetCellStyle("all_files", cellName(3, row), cellName(3, row), styles.VCenter)
		f.SetCellValue("all_files", cellName(4, row), r.num)
		f.SetCellStyle("all_files", cellName(4, row), cellName(4, row), styles.Center)
		f.SetCellValue("all_files", cellName(5, row), r.shared)
		f.SetCellStyle("all_files", cellName(5, row), cellName(5, row), styles.Center)
		f.SetCellValue("all_files", cellName(6, row), r.cpuOnly)
		f.SetCellStyle("all_files", cellName(6, row), cellName(6, row), styles.Center)
		f.SetCellValue("all_files", cellName(7, row), r.npuOnly)
		f.SetCellStyle("all_files", cellName(7, row), cellName(7, row), styles.Center)
		row++
	}
	// A/B/C 层级合并：A 相同即合并，A+B 相同才合并 B，A+B+C 全同才合并 C
	mergeHierarchical(f, "all_files", 2, row-1, []int{0, 1, 2})
	setGeneratedDimension(f, "all_files", len(headers)-1, row-1)
}

// mergeHierarchical 层级合并（对齐 Python merge_hierarchical）：
// cols 靠前的是外层——cols[0] 相同即合并；cols[1] 需 cols[0:2] 全同；
// cols[2] 需 cols[0:3] 全同。数据须已按 cols 排序。
func mergeHierarchical(f *excelize.File, sheet string, startRow, endRow int, cols []int) {
	if endRow <= startRow || len(cols) == 0 {
		return
	}
	val := func(row, col int) string {
		v, _ := f.GetCellValue(sheet, cellName(col, row))
		return v
	}
	for level := range cols {
		prefix := func(row int) string {
			parts := make([]string, level+1)
			for i := 0; i <= level; i++ {
				parts[i] = val(row, cols[i])
			}
			return strings.Join(parts, "\x00")
		}
		mergeStart := startRow
		prev := prefix(startRow)
		for row := startRow + 1; row <= endRow; row++ {
			cur := prefix(row)
			if cur != prev {
				if row-1 > mergeStart {
					f.MergeCell(sheet, cellName(cols[level], mergeStart), cellName(cols[level], row-1))
				}
				mergeStart = row
				prev = cur
			}
		}
		if endRow > mergeStart {
			f.MergeCell(sheet, cellName(cols[level], mergeStart), cellName(cols[level], endRow))
		}
	}
}

func allTestcaseBaseStyle(styles *ReportStyles, col int) int {
	switch col {
	case 4, 7, 8: // E/H/I 居中
		return styles.Center
	case 5, 6: // F/G 换行
		return styles.WrapVCenter
	default: // A/B/C/D/J 垂直居中
		return styles.VCenter
	}
}

// maxCellChars 是 xlsx 单元格字符串上限（openpyxl 与 excelize 均在写入时
// 静默截断到该字符数）。Python 流水线中 classify_failed 从 all_testcases.xlsx
// 回读消息再分类，故超长消息等效于截断后分类；Go 侧需复刻该语义。
const maxCellChars = 32767

// truncateCellString 按码点截断到单元格上限，对齐 openpyxl 截断行为。
func truncateCellString(s string) string {
	if r := []rune(s); len(r) > maxCellChars {
		return string(r[:maxCellChars])
	}
	return s
}

func writeFailedTestcases(path string, orderedFiles []fileGroup, ctx *reportContext, cat *Categorizer) ([]countKV, error) {
	f := excelize.NewFile()
	styles := newReportStyles(f)

	// 15 列，对齐 /tmp/20260909 classify_failed.py FAILED_COLUMNS
	headers := []string{"Classification", "Specialization", "File", "nodeid", "执行结果", "报错日志", "失败大类", "分类依据", "可能是CANN问题", "是否转CANN", "是否屏蔽", "屏蔽原因", "跟踪链接", "是否可修复", "备注"}
	widths := []float64{20, 25, 55, 90, 14, 80, 22, 50, 16, 14, 14, 20, 30, 14, 30}

	type rec struct {
		classification, specialization, file, nodeid, status, message, category, evidence, rootCause string
	}

	var allRecords []rec
	var opRecords []rec
	grouped := map[string][]rec{}
	for _, fg := range orderedFiles {
		fc := classifyFile(ctx.fileMap, fg.path)
		for _, tc := range fg.cases {
			if tc.Status != "failed" && tc.Status != "error" {
				continue
			}
			unsupported, _ := classifyCase(tc.Status, tc.Message, ctx.ops, ctx.unsupported)
			if unsupported == "是" {
				continue
			}
			// nodeid 命中 CUDA 专属文件 → 直接归类「CUDA专属」（优先于日志匹配）
			if strings.Contains(tc.NodeID, "test/distributed/rpc/cuda/test_tensorpipe_agent.py") {
				r := rec{fc.Classification, fc.Specialization, fg.path, tc.NodeID, tc.Status, tc.Message, "CUDA专属", "test/distributed/rpc/cuda/test_tensorpipe_agent.py", ""}
				allRecords = append(allRecords, r)
				key := fc.Classification + "+" + fc.Specialization
				grouped[key] = append(grouped[key], r)
				continue
			}
			// nodeid 命中滞后解耦文件 → 直接归类「滞后解耦文件」
			if strings.Contains(tc.NodeID, "test/distributed/rpc/test_tensorpipe_agent.py") {
				r := rec{fc.Classification, fc.Specialization, fg.path, tc.NodeID, tc.Status, tc.Message, "滞后解耦文件", "test/distributed/rpc/test_tensorpipe_agent.py", ""}
				allRecords = append(allRecords, r)
				key := fc.Classification + "+" + fc.Specialization
				grouped[key] = append(grouped[key], r)
				continue
			}
			// api-ATen 未支持（优先级高于 disabled_ops.json）：完全匹配（词边界），
			// 「算子失败用例」sheet 写命中的 API/ATen 名，
			// all_failed/分组 sheet 失败大类固定为「ATen未实现」。
			if name := checkAPIATenInMessage(tc.Message, ctx.apiATen); name != "" {
				opRecords = append(opRecords, rec{fc.Classification, fc.Specialization, fg.path, tc.NodeID, tc.Status, tc.Message, name, name, ""})
				r := rec{fc.Classification, fc.Specialization, fg.path, tc.NodeID, tc.Status, tc.Message, "ATen未实现", name, ""}
				allRecords = append(allRecords, r)
				key := fc.Classification + "+" + fc.Specialization
				grouped[key] = append(grouped[key], r)
				continue
			}
			// 算子命中（disabled_ops.json）：分类依据=算子名；
			// 「算子失败用例」sheet 的失败大类按算子名称分，
			// all_failed/分组 sheet 的失败大类固定为「算子失败-SEG」。
			if op := checkOpsInMessage(tc.Message, ctx.ops); op != "" {
				opRecords = append(opRecords, rec{fc.Classification, fc.Specialization, fg.path, tc.NodeID, tc.Status, tc.Message, op, op, ""})
				r := rec{fc.Classification, fc.Specialization, fg.path, tc.NodeID, tc.Status, tc.Message, "算子失败-SEG", op, ""}
				allRecords = append(allRecords, r)
				key := fc.Classification + "+" + fc.Specialization
				grouped[key] = append(grouped[key], r)
				continue
			}
			// Python classify_failed 从 all_testcases.xlsx 回读消息再分类，
			// 超长消息已被单元格上限截断到 32767 字符——此处同样以截断后消息分类
			category, evidence, rootCause := cat.Categorize(truncateCellString(tc.Message))
			key := fc.Classification + "+" + fc.Specialization
			r := rec{fc.Classification, fc.Specialization, fg.path, tc.NodeID, tc.Status, tc.Message, category, evidence, rootCause}
			allRecords = append(allRecords, r)
			grouped[key] = append(grouped[key], r)
		}
	}

	categoryCounts := map[string]int{}
	var categoryOrder []string
	for _, r := range allRecords {
		if _, ok := categoryCounts[r.category]; !ok {
			categoryOrder = append(categoryOrder, r.category)
		}
		categoryCounts[r.category]++
	}
	counts := make([]countKV, 0, len(categoryOrder))
	for _, name := range categoryOrder {
		counts = append(counts, countKV{name, categoryCounts[name]})
	}

	groupKeys := make([]string, 0, len(grouped))
	for k := range grouped {
		groupKeys = append(groupKeys, k)
	}
	sort.Strings(groupKeys)

	writeFailedSheet := func(sheet string, records []rec) {
		if idx, _ := f.GetSheetIndex(sheet); idx < 0 {
			f.NewSheet(sheet)
		}
		writeHeader(f, sheet, headers, styles.HeaderFont)
		for i, w := range widths {
			f.SetColWidth(sheet, colLetter(i), colLetter(i), w)
		}
		row := 2
		for _, r := range records {
			for col, v := range []string{r.classification, r.specialization, r.file, r.nodeid, r.status, r.message} {
				cell := cellName(col, row)
				setCellValueSkippingEmpty(f, sheet, cell, v)
				f.SetCellStyle(sheet, cell, cell, styles.ThinBorder)
			}
			f.SetCellStyle(sheet, cellName(4, row), cellName(4, row), styles.FailedFill)

			setCellValueSkippingEmpty(f, sheet, cellName(6, row), r.category)
			f.SetCellStyle(sheet, cellName(6, row), cellName(6, row), styles.WrapLeft)
			setCellValueSkippingEmpty(f, sheet, cellName(7, row), r.evidence)
			f.SetCellStyle(sheet, cellName(7, row), cellName(7, row), styles.WrapLeft)

			// I 列：可能是CANN问题（分类名命中 unsupported_log.json cann_categories）
			if ctx.unsupported.IsCANNCategory(r.category) {
				f.SetCellValue(sheet, cellName(8, row), "是")
			}

			for col := 8; col < 14; col++ {
				f.SetCellStyle(sheet, cellName(col, row), cellName(col, row), styles.Center)
			}

			// O 列：备注（根因/处理建议，来自分类的 root_cause 字段）
			setCellValueSkippingEmpty(f, sheet, cellName(14, row), r.rootCause)
			f.SetCellStyle(sheet, cellName(14, row), cellName(14, row), styles.WrapLeft)
			row++
		}
		setGeneratedDimension(f, sheet, len(headers)-1, row-1)
		if len(records) > 1 {
			mergeIdenticalCells(f, sheet, 2, row-1, []int{0, 1, 2})
		}
	}

	if len(allRecords) == 0 && len(groupKeys) == 0 && len(opRecords) == 0 {
		f.SetSheetName("Sheet1", "all_failed")
		writeFailedSheet("all_failed", nil)
		return counts, f.SaveAs(path)
	}

	f.SetSheetName("Sheet1", "all_failed")
	writeFailedSheet("all_failed", allRecords)
	for _, key := range groupKeys {
		writeFailedSheet(safeSheetName(key), grouped[key])
	}
	if len(opRecords) > 0 {
		writeFailedSheet("算子失败用例", opRecords)
	}
	return counts, f.SaveAs(path)
}

// partitionShouldNotDo 将文件组按是否命中 ShouldNotDo 集合切分。
func partitionShouldNotDo(files []fileGroup, shouldNotDo map[string]bool) (normal, excluded []fileGroup) {
	for _, fg := range files {
		if shouldNotDo[fg.path] {
			excluded = append(excluded, fg)
		} else {
			normal = append(normal, fg)
		}
	}
	return normal, excluded
}

// partitionSkippedSND 将黑名单跳过用例按文件是否命中 ShouldNotDo 集合切分，
// SND 文件的用例从主报告（黑名单 sheet / md 统计）移出并归入 SND 输出。
func partitionSkippedSND(skipped []*models.SkippedCase, shouldNotDo map[string]bool) (normal, excluded []*models.SkippedCase) {
	for _, sc := range skipped {
		if shouldNotDo[sc.FilePath] {
			excluded = append(excluded, sc)
		} else {
			normal = append(normal, sc)
		}
	}
	return normal, excluded
}

// writeShouldNotDoTestcases 将 ShouldNotDo 文件的用例单独输出：两个 sheet，
// 「ShouldNotDo」为运行明细（含全部状态），「黑名单跳过」为 SND 文件被黑名单跳过的用例。
func writeShouldNotDoTestcases(path string, orderedFiles []fileGroup, skipped []*models.SkippedCase, ctx *reportContext) error {
	f := excelize.NewFile()
	styles := newReportStyles(f)

	records := buildAllRecords(orderedFiles, ctx)

	f.SetSheetName("Sheet1", "ShouldNotDo")
	writeHeader(f, "ShouldNotDo", allTestcasesHeaders, styles.HeaderFont)
	for i, w := range allTestcasesWidths {
		f.SetColWidth("ShouldNotDo", colLetter(i), colLetter(i), w)
	}
	row := 2
	for _, r := range records {
		writeTestcaseRow(f, "ShouldNotDo", row, r, styles)
		row++
	}
	setGeneratedDimension(f, "ShouldNotDo", len(allTestcasesHeaders)-1, row-1)

	writeBlacklistSheet(f, styles, "黑名单跳过", skipped, ctx)

	return f.SaveAs(path)
}

type disabledEntry struct {
	Category string `json:"category"`
	Reason   string `json:"reason"`
	Issue    string `json:"issue"`
}

type runningEntry struct {
	Reason string `json:"reason"`
}

// writeBlacklistJSONs 生成 disabled_testcases.json / running_skiped_testcases.json，
// 对齐 /tmp/20260909 parse_blacklist.py（Step4 按 skip_source 拆分 + Step5/5.5 从用例增量补充），
// 键序 = 插入序。算子命中（disabled_ops.json）不再增量写入 disabled（改入 failed_testcases 算子失败用例）。
func writeBlacklistJSONs(disabledPath, runningPath string, orderedFiles []fileGroup, ctx *reportContext, skipped []*models.SkippedCase) error {
	typeMap := ctx.unsupported.TypeMap()

	disabled := &orderedDisabledJSON{seen: map[string]bool{}, disabledVals: map[string]disabledEntry{}}
	running := &orderedDisabledJSON{seen: map[string]bool{}, runningVals: map[string]runningEntry{}}

	for _, sc := range skipped {
		if sc.NodeID == "" {
			continue
		}
		switch {
		case sc.SkipSource == "running_skiped_testcases.json":
			if running.seen[sc.NodeID] {
				continue
			}
			running.seen[sc.NodeID] = true
			running.keys = append(running.keys, sc.NodeID)
			running.runningVals[sc.NodeID] = runningEntry{Reason: sc.SkipReason}
		// disabled 来源：skip_source 存在带 d（disabled_testcases）与不带 d（disable_testcases）
		// 两种拼写，后缀可能是 .json / _a3_all / _a5_all 等，统一按子串匹配归入 disabled。
		case strings.Contains(sc.SkipSource, "disabled_testcases") || strings.Contains(sc.SkipSource, "disable_testcases"):
			if disabled.seen[sc.NodeID] {
				continue
			}
			disabled.seen[sc.NodeID] = true
			disabled.keys = append(disabled.keys, sc.NodeID)
			disabled.disabledVals[sc.NodeID] = disabledEntry{
				Category: sc.SkipCategory, Reason: sc.SkipReason, Issue: sc.Issue,
			}
		}
	}

	// 增量补充：all_testcases 中不支持用例（pattern 或 op 命中）-> disabled（Step5）
	// 状态 skipped 且 skip 原生日志命中 running_skiped 关键词 -> running（Step5.5）
	for _, fg := range orderedFiles {
		for _, tc := range fg.cases {
			if tc.NodeID == "" {
				continue
			}
			if tc.Status == "failed" || tc.Status == "error" {
				_, reason := classifyCase(tc.Status, tc.Message, ctx.ops, ctx.unsupported)
				if reason != "" && !disabled.seen[tc.NodeID] {
					category := typeMap[strings.ToLower(reason)]
					disabled.seen[tc.NodeID] = true
					disabled.keys = append(disabled.keys, tc.NodeID)
					disabled.disabledVals[tc.NodeID] = disabledEntry{
						Category: category,
						Reason:   reason,
						Issue:    ctx.unsupported.CategoryIssue(category),
					}
				}
			}
			if tc.Status == "skipped" {
				firstLine := extractFirstLine(tc.Message)
				if firstLine != "" && ctx.unsupported.checkRunningSkiped(firstLine) && !running.seen[tc.NodeID] {
					running.seen[tc.NodeID] = true
					running.keys = append(running.keys, tc.NodeID)
					running.runningVals[tc.NodeID] = runningEntry{Reason: firstLine}
				}
			}
		}
	}

	var b bytes.Buffer
	writeOrderedDisabled(&b, disabled)
	if err := os.WriteFile(disabledPath, b.Bytes(), 0644); err != nil {
		return err
	}
	b.Reset()
	writeOrderedRunning(&b, running)
	return os.WriteFile(runningPath, b.Bytes(), 0644)
}

// jsonStr 输出与 Python json.dumps(s, ensure_ascii=False) 一致的字符串字面量
// （不 HTML 转义）。
func jsonStr(s string) string {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(s); err != nil {
		return `""`
	}
	return strings.TrimSuffix(buf.String(), "\n")
}

func writeOrderedDisabled(b *bytes.Buffer, o *orderedDisabledJSON) {
	b.WriteString("{\n")
	for i, k := range o.keys {
		comma := ","
		if i == len(o.keys)-1 {
			comma = ""
		}
		e := o.disabledVals[k]
		inner := fmt.Sprintf(`{"category": %s, "reason": %s, "issue": %s}`,
			jsonStr(e.Category), jsonStr(e.Reason), jsonStr(e.Issue))
		b.WriteString(fmt.Sprintf("    %s: %s%s\n", jsonStr(k), inner, comma))
	}
	b.WriteString("}\n")
}

func writeOrderedRunning(b *bytes.Buffer, o *orderedDisabledJSON) {
	b.WriteString("{\n")
	for i, k := range o.keys {
		comma := ","
		if i == len(o.keys)-1 {
			comma = ""
		}
		e := o.runningVals[k]
		inner := fmt.Sprintf(`{"reason": %s}`, jsonStr(e.Reason))
		b.WriteString(fmt.Sprintf("    %s: %s%s\n", jsonStr(k), inner, comma))
	}
	b.WriteString("}\n")
}

type orderedDisabledJSON struct {
	keys         []string
	seen         map[string]bool
	disabledVals map[string]disabledEntry
	runningVals  map[string]runningEntry
}

func writeHeader(f *excelize.File, sheet string, headers []string, styleID int) {
	for i, h := range headers {
		cell := cellName(i, 1)
		f.SetCellValue(sheet, cell, h)
		f.SetCellStyle(sheet, cell, cell, styleID)
	}
}

func mergeIdenticalCells(f *excelize.File, sheet string, startRow, endRow int, cols []int) {
	for _, col := range cols {
		mergeStart := startRow
		for row := startRow + 1; row <= endRow; row++ {
			prev, _ := f.GetCellValue(sheet, cellName(col, row-1))
			curr, _ := f.GetCellValue(sheet, cellName(col, row))
			if prev != curr {
				if row-1 > mergeStart {
					f.MergeCell(sheet, cellName(col, mergeStart), cellName(col, row-1))
				}
				mergeStart = row
			}
		}
		if endRow > mergeStart {
			f.MergeCell(sheet, cellName(col, mergeStart), cellName(col, endRow))
		}
	}
}

// safeSheetName 按 Python group_key[:31] 语义截断（码点，Excel sheet 名上限 31），
// 并替换 excelize 不接受的字符（真实组名不含，防御性）。
func safeSheetName(name string) string {
	if utf8.RuneCountInString(name) > 31 {
		r := []rune(name)
		name = string(r[:31])
	}
	name = strings.ReplaceAll(name, ":", "_")
	name = strings.ReplaceAll(name, "\\", "_")
	name = strings.ReplaceAll(name, "/", "_")
	return name
}

func cellName(col, row int) string {
	return fmt.Sprintf("%s%d", colLetter(col), row)
}

func colLetter(idx int) string {
	return string(rune('A' + idx))
}

func zipFiles(zipPath string, files []string) (int64, error) {
	f, err := os.Create(zipPath)
	if err != nil {
		return 0, err
	}
	defer f.Close()

	w := zip.NewWriter(f)
	var totalSize int64
	for _, filePath := range files {
		data, err := os.ReadFile(filePath)
		if err != nil {
			return 0, err
		}
		zw, err := w.Create(filepath.Base(filePath))
		if err != nil {
			return 0, err
		}
		n, err := io.Copy(zw, bytes.NewReader(data))
		if err != nil {
			return 0, err
		}
		totalSize += n
	}
	if err := w.Close(); err != nil {
		return 0, err
	}
	return totalSize, nil
}
