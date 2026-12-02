import json
from unittest.mock import patch

if __package__:
    from . import test_t09_integration as fixtures
else:
    import test_t09_integration as fixtures


class LocalSummaryTests(fixtures.T09AppBase):
    def live_like_resume(self):
        sections = [
            "第 1 页", "第 1 页", "个人技能", "工作经历 > 公司甲", "工作经历 > 公司乙",
            "工作经历 > 公司乙", "-____ > 项目经历",
            "-____ > 项目经历 > 项目甲", "项目经历 > 项目甲", "项目经历 > 项目甲",
            "项目经历 > 项目乙", "第 3 页 > 学习培训", "第 3 页 > 课程",
            "第 3 页 > 项目丙", "第 3 页 > 项目丙", "第 3 页 > 项目丁",
            "第 3 页 > 项目戊", "第 4 页", "教育经历", "教育经历", "兴趣爱好", "致谢",
        ]
        return [{"chunk_id": f"{self.doc1.id}:v1:c{i}", "doc_id": self.doc1.id,
                 "seq": i, "section": section, "page": 3 if i >= 11 else 2,
                 "content": f"合成职责技术成果详情{i}。" + "真实说明" * 130}
                for i, section in enumerate(sections)]

    def test_section_selection_covers_five_projects_before_adjacent_details(self):
        from services import local_summary as summary

        index = [{key: value for key, value in row.items() if key != "content"}
                 for row in self.live_like_resume()]
        selected = summary.select_section_chunks(index, "简历里有哪些项目经历")
        self.assertEqual([row["seq"] for row in selected], [6, 7, 8, 10, 13, 14, 15, 16])
        self.assertEqual({row["group"] for row in selected},
                         {"", "项目甲", "项目乙", "项目丙", "项目丁", "项目戊"})
        self.assertEqual(selected[0]["section"], "项目经历")
        self.assertEqual(selected[-1]["section"], "第 3 页 · 项目戊")
        self.assertEqual(summary.select_section_chunks(index, "总结简历"), [])

    def test_grouped_names_preserve_parentheses_and_leading_dates(self):
        from services import local_summary as summary

        names = [
            "合成资产平台（DAM）",
            "2018.07-2020.04 合成产品线（模块A/ 模块B/ 模块C）",
        ]
        answer = (f"- **{names[0]}**：职责\n- `{names[1]}`：成果\n"
                  "- 项目经历：总览\n- 学习培训：课程")
        validated = summary._validated_answer(answer, names, set(names))
        self.assertEqual(len(validated.splitlines()), 2)
        for name in names:
            self.assertIn(name, validated)
        self.assertNotIn("总览", validated)
        self.assertNotIn("课程", validated)
        spaced_name = "合成知识库 RAG 问答系统"
        for name in (spaced_name, names[1]):
            with self.subTest(whitespace_group=name):
                compact = "".join(name.split())
                self.assertEqual(
                    summary._validated_answer(f"- **{compact}**：职责", [name], {name}),
                    f"- {name}：职责",
                )
        self.assertEqual(summary._validated_answer(
            f"- {names[0]}：职责\n- 合成资产平台：另一个组",
            names, {names[0], "合成资产平台"}).count("\n"), 1)

        rows = [
            {"chunk_id": f"{self.doc1.id}:v1:c{i}", "doc_id": self.doc1.id, "seq": i,
             "section": section, "page": 3, "content": "合成职责、技术与成果。"}
            for i, section in enumerate(["项目经历", *[f"第 3 页 > {name}" for name in names]])
        ]
        with (patch.object(summary.IntegrationService, "document_chunk_index", return_value=rows),
              patch.object(summary.IntegrationService, "document_chunk_contents", return_value=rows),
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
              patch.object(summary, "ChatOllama") as model):
            model.return_value.invoke.return_value.content = answer
            result = self.submit(doc_id=self.doc1.id).get_json()["data"]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["answer"].splitlines()), 2)
        self.assertEqual(len(result["sources"]), 2)
        for name in names:
            self.assertIn(name, result["answer"])
            self.assertTrue(any(name in label for label in result["sources"]))

    def test_source_labels_neutralize_legacy_name_and_internal_prefix(self):
        from services import local_summary as summary

        groups = ["项目甲", "项目乙", "项目丙", "项目丁", "项目戊"]
        rows = [{"file_name": "-____.pdf", "page": 2 if index < 4 else 3,
                 "section": f"项目经历 · {group}", "group": group,
                 "content": "合成职责、技术与成果。"}
                for index, group in enumerate(groups)]
        labels = summary._sources(rows)
        self.assertEqual(labels, [
            "《PDF》第2页 项目甲", "《PDF》第2页 项目乙", "《PDF》第2页 项目丙",
            "《PDF》第2页 项目丁", "《PDF》第3页 项目戊",
        ])
        self.assertNotIn("-____", " ".join(labels))
        self.assertNotIn("项目经历", " ".join(labels))
        self.assertNotIn(">", " ".join(labels))

        passages = summary._passages(
            [{"chunk_id": "1:v1:c0", "doc_id": 1, "file_name": "-____.pdf",
              "page": 3, "section": "-____ > 项目经历 > 项目甲",
              "group": "项目甲", "content": "合成职责。"}],
            doc_id=1, file_name="真实简历.pdf")
        self.assertEqual(passages[0]["file_name"], "真实简历.pdf")
        self.assertEqual(summary._sources(passages), ["《真实简历.pdf》第3页 项目甲"])

    def test_group_bullets_keep_all_five_when_answer_is_compacted(self):
        from services import local_summary as summary

        groups = ["项目甲", "项目乙", "项目丙", "项目丁", "项目戊"]
        answer = "\n".join(f"- {group}：" + "第一句职责。" * 40 for group in groups)
        compacted = summary._fit_bullets(answer.splitlines(), 400)
        self.assertLessEqual(len(compacted), 400)
        for group in groups:
            self.assertIn(f"- {group}：", compacted)
        self.assertNotRegex(compacted, r"[^。！？；!?;]…")
        self.assertEqual(
            summary._clip_text("第一句完整。第二句完整。" + "后续句子" * 50, 20),
            "第一句完整。第二句完整。…")

    def test_display_alias_keeps_real_name_without_mutating_stored_row(self):
        from services import local_summary as summary

        rows = self.live_like_resume()
        self.doc1.file_name = "-____.pdf"
        self.doc1.file_type = "pdf"
        fixtures.db.session.commit()
        names = ["项目甲", "项目乙", "项目丙", "项目丁", "项目戊"]
        with (patch.object(summary.IntegrationService, "document_chunk_index", return_value=rows),
              patch.object(summary.IntegrationService, "document_chunk_contents", return_value=rows),
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
              patch.object(summary, "ChatOllama") as factory):
            factory.return_value.invoke.return_value.content = "\n".join(
                f"- {name}：合并职责、技术与成果" for name in names)
            data = self.submit(doc_id=self.doc1.id,
                               display_name="真实简历.pdf").get_json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertEqual(len(data["sources"]), 5)
        for name in names:
            self.assertTrue(any(name in label for label in data["sources"]))
        self.assertTrue(all("《真实简历.pdf》" in label for label in data["sources"]))
        joined = " ".join(data["sources"])
        for forbidden in ("-____", "项目经历", ">"):
            self.assertNotIn(forbidden, joined)
        # Display metadata is request-scoped only.
        self.assertEqual(fixtures.db.session.get(type(self.doc1), self.doc1.id).file_name,
                         "-____.pdf")

    def test_display_alias_is_scoped_to_the_selected_document(self):
        from services import local_summary as summary

        hits = self.resume(["项目A", "项目B"])
        with (patch.object(summary.IntegrationService, "search", return_value={"results": hits}),
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
              patch.object(summary, "ChatOllama") as factory):
            factory.return_value.invoke.return_value.content = "- 项目A\n- 项目B"
            data = self.submit(display_name="另一份文档.pdf").get_json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["sources"])
        self.assertFalse(any("另一份文档.pdf" in label for label in data["sources"]))
        self.assertTrue(any("简历.pdf" in label for label in data["sources"]))

    def test_empty_selected_contents_use_authorized_retrieval_fallback(self):
        from services import local_summary as summary

        rows = self.live_like_resume()
        hits = self.resume(["项目甲", "项目乙"])
        for contents in ([], [{**rows[7], "content": "   "}]):
            with (self.subTest(contents_count=len(contents)),
                  patch.object(summary.IntegrationService, "document_chunk_index", return_value=rows),
                  patch.object(summary.IntegrationService, "document_chunk_contents",
                               return_value=contents),
                  patch.object(summary.IntegrationService, "document_excerpts", return_value={
                      "status_name": "indexed", "active_version": 1, "excerpts": hits,
                  }) as uniform,
                  patch.object(summary.IntegrationService, "search",
                               return_value={"results": hits}) as search,
                  patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
                  patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
                  patch.object(summary, "ChatOllama") as model):
                model.return_value.invoke.return_value.content = "- 项目甲：职责\n- 项目乙：成果"
                result = self.submit(doc_id=self.doc1.id).get_json()["data"]
                self.assertEqual(result["status"], "ok")
                self.assertEqual(len(result["excerpts"]), 2)
                uniform.assert_called_once()
                search.assert_called_once()

    def test_metadata_primitive_never_requests_documents(self):
        from services.vector_store import VectorStore
        with patch.object(VectorStore, "get") as store:
            store.return_value.get.return_value = {
                "ids": ["1:v1:c0"], "metadatas": [{"section": "项目经历"}],
            }
            self.assertEqual(VectorStore.get_chunk_metadata(["1:v1:c0"]),
                             {"1:v1:c0": {"section": "项目经历"}})
            store.return_value.get.assert_called_once_with(
                ids=["1:v1:c0"], include=["metadatas"])

    def test_document_index_and_selected_contents_validate_scope_and_active_version(self):
        from services.integration_auth import IntegrationPrincipal
        from services.integration_service import IntegrationError, IntegrationService
        from services.vector_store import VectorStore

        principal = IntegrationPrincipal("test", self.user.username, self.user.id,
                                         (self.kb1.id,), frozenset({"ask"}))
        self.version1.expected_chunk_count = 22
        self.version1.chunk_count = 22
        fixtures.db.session.commit()
        rows = self.live_like_resume()
        metadata = {row["chunk_id"]: {
            "doc_id": self.doc1.id, "ver_key": self.version1.ver_key,
            "chunk_id": row["chunk_id"], "section": row["section"], "page": row["page"],
        } for row in rows}
        content_rows = {row["chunk_id"]: {"metadata": metadata[row["chunk_id"]],
                                          "content": row["content"]} for row in rows}
        with (patch.object(VectorStore, "get_chunk_metadata", return_value=metadata) as meta_read,
              patch.object(VectorStore, "get_chunks", return_value=content_rows) as text_read):
            index = IntegrationService.document_chunk_index(principal, self.doc1.id)
            self.assertEqual(len(index), 22)
            self.assertTrue(all(set(row) == {"chunk_id", "seq", "section", "page"} for row in index))
            text_read.assert_not_called()
            ids = [rows[i]["chunk_id"] for i in (6, 7, 8, 10, 13, 14, 15, 16)]
            contents = IntegrationService.document_chunk_contents(principal, self.doc1.id, ids)
            text_read.assert_called_once_with(ids)
            self.assertEqual(len(contents), 8)
            self.assertTrue(all(len(row["content"]) <= 400 for row in contents))
            with self.assertRaises(IntegrationError):
                IntegrationService.document_chunk_contents(principal, self.doc1.id,
                                                           [rows[0]["chunk_id"]] * 9)
            with self.assertRaises(IntegrationError):
                IntegrationService.document_chunk_contents(principal, self.doc1.id,
                                                           [f"{self.doc2.id}:v1:c0"])
            with self.assertRaises(IntegrationError):
                IntegrationService.document_chunk_index(principal, self.doc2.id)

            def switch_version(*args):
                self.doc1.active_version_id = None
                fixtures.db.session.commit()
                return metadata

            meta_read.side_effect = switch_version
            self.assertEqual(IntegrationService.document_chunk_index(principal, self.doc1.id), [])

    def test_live_like_section_summary_uses_selected_content_only(self):
        from services import local_summary as summary

        rows = self.live_like_resume()
        replacements = {
            "项目甲": "合成知识库 RAG 问答系统",
            "项目丙": "2018.07-2020.04 合成产品线（模块A/ 模块B/ 模块C）",
        }
        for row in rows:
            for original, replacement in replacements.items():
                row["section"] = row["section"].replace(original, replacement)
        index = [{key: value for key, value in row.items() if key != "content"} for row in rows]
        names = [replacements["项目甲"], "项目乙", replacements["项目丙"], "项目丁", "项目戊"]
        with (patch.object(summary.IntegrationService, "document_chunk_index", return_value=index),
              patch.object(summary.IntegrationService, "document_chunk_contents",
                           side_effect=lambda principal, doc, ids:
                           [row for row in rows if row["chunk_id"] in ids]) as contents,
              patch.object(summary.IntegrationService, "search",
                           return_value={"results": [rows[i] for i in (6, 7, 17, 2)]}) as search,
              patch.object(summary.IntegrationService, "document_excerpts",
                           return_value={"excerpts": [rows[i] for i in (0, 4, 7, 12, 17, 21)]}) as uniform,
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
              patch.object(summary, "ChatOllama") as factory):
            model = factory.return_value
            model.invoke.return_value.content = (
                "- 项目经历：总览\n- 学习培训：学习\n" +
                "\n".join(f"- {''.join(name.split())}：合并职责、技术与成果" for name in names))
            data = self.submit(doc_id=self.doc1.id).get_json()["data"]
            self.assertEqual(data["status"], "ok")
            self.assertEqual(len(data["answer"].splitlines()), 5)
            self.assertEqual(len(data["sources"]), 5)
            self.assertEqual(len(data["excerpts"]), 8)
            prompt = json.loads(model.invoke.call_args.args[0][1][1])
            self.assertNotIn("学习培训", str(prompt))
            self.assertNotIn("课程", str(prompt))
            self.assertTrue(all(isinstance(value, str) for value in prompt["原文片段"].values()))
            self.assertEqual(set(prompt["分组"].values()) - {"章节概述（不列为条目）"}, set(names))
            self.assertLessEqual(sum(map(len, prompt["原文片段"].values())), 3200)
            self.assertLess(len(model.invoke.call_args.args[0][1][1]), 3700)
            for name in names:
                self.assertIn(name, data["answer"])
                self.assertTrue(any(name in label for label in data["sources"]))
            for forbidden in ("seq", "chunk_id", "doc_id", "kb_id", "学习培训"):
                self.assertNotIn(forbidden, str(data))
            chosen = contents.call_args.args[2]
            self.assertEqual(chosen, [rows[i]["chunk_id"] for i in (6, 7, 8, 10, 13, 14, 15, 16)])
            search.assert_not_called()
            uniform.assert_not_called()
            model.invoke.return_value.content = "\n".join(
                f"- {''.join(name.split())}：合成模型描述" for name in [*names[:3], names[0]])
            completed = self.submit(doc_id=self.doc1.id).get_json()["data"]
            self.assertEqual(len(completed["answer"].splitlines()), 5)
            self.assertEqual(len(completed["sources"]), 5)
            for name in names:
                self.assertEqual(completed["answer"].count(f"- {name}："), 1)
            for seq in (15, 16):
                self.assertIn(f"合成职责技术成果详情{seq}。", completed["answer"])
            self.assertNotIn("学习培训", completed["answer"])
            self.assertNotIn("项目经历：", completed["answer"])
            self.assertLessEqual(len(completed["answer"]), 1000)
            model.invoke.return_value.content = "- 项目经历：概述\n- 学习培训：课程"
            failed = self.submit(doc_id=self.doc1.id).get_json()["data"]
            self.assertEqual(failed["status"], "unavailable")
            self.assertEqual(len(failed["excerpts"]), 8)

    def submit(self, **fields):
        return self.client.post("/api/integration/summarize",
                                json={"question": "简历里有哪些项目经历",
                                      "kb_id": self.kb1.id, **fields},
                                headers=self.int_headers())

    def resume(self, titles):
        return [{"chunk_id": f"{self.doc1.id}:v1:c{i}", "doc_id": self.doc1.id,
                 "file_name": "简历.pdf", "page": i + 1, "section": "经历",
                 "content": title + "。" + "原文说明" * 200}
                for i, title in enumerate(titles)]

    def test_missing_named_project_d_never_calls_ollama(self):
        from services import local_summary as summary

        hits = self.resume(["项目A", "项目B", "项目C", "教育", "技能"])
        with (patch.object(summary.IntegrationService, "search", return_value={"results": hits}),
              patch.object(summary, "ChatOllama") as model,
              patch.object(summary.ResourceScheduler, "acquire") as acquire):
            result = self.submit(question="简历里有没有 D 项目经历？").get_json()["data"]
            self.assertEqual(result["status"], "no_match")
            self.assertEqual(result["answer"], "")
            self.assertIsNone(summary._invoke("简历里有没有 D 项目经历？", hits, doc_id=None))
            model.assert_not_called()
            acquire.assert_not_called()

    def test_generic_questions_and_quoted_source_labels_reach_ollama(self):
        from services import local_summary as summary

        hits = self.resume(["项目A", "项目B", "项目C"])
        for hit in hits:
            hit.update(file_name="合成简历.pdf", section="核心项目")
        with (patch.object(summary.IntegrationService, "search", return_value={"results": hits}),
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
              patch.object(summary, "ChatOllama") as factory):
            invoke = factory.return_value.invoke
            invoke.return_value.content = "- 项目A\n- 项目B\n- 项目C"
            generic_questions = (
                "刚才上传的PDF里有哪些 content",
                "请总结 resume projects",
                "Please describe the contents of the resume PDF",
            )
            for question in generic_questions:
                with self.subTest(entity_question=question):
                    self.assertEqual(summary._explicit_entities(question), set())
            for question in (*generic_questions, "刚才上传的PDF内容",
                             "Please LIST the skills and work experience on my CV",
                             "《合成简历.pdf》里有哪些项目", "「核心项目」有哪些？"):
                with self.subTest(question=question):
                    invoke.reset_mock()
                    result = self.submit(question=question).get_json()["data"]
                    self.assertEqual(result["status"], "ok")
                    invoke.assert_called_once()
                    prompt = json.loads(invoke.call_args.args[0][1][1])
                    self.assertEqual(list(prompt["原文片段"].values()),
                                     [row["content"] for row in result["excerpts"]])
            self.assertEqual(summary._explicit_entities("简历里有哪些 Python 项目"), {"Python"})
            self.assertEqual(
                summary._explicit_entities("Kubernetes AzureX PMP C++ 2024 AWS-1 k8s node.js"),
                {"Kubernetes", "AzureX", "PMP", "C++", "2024", "AWS-1", "k8s", "node.js"},
            )
            self.assertEqual(summary._explicit_entities("有没有「postgres」技能"), {"postgres"})

    def test_named_entity_checks_use_quotes_case_spacing_and_token_boundaries(self):
        from services import local_summary as summary

        hits = self.resume(["项目ABC", "azure   cloud", "PMP证书"])
        with (patch.object(summary.IntegrationService, "search", return_value={"results": hits}),
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
              patch.object(summary, "ChatOllama") as factory):
            factory.return_value.invoke.return_value.content = "找到了相关原文。"
            for question in ("简历里有没有「Azure Cloud」技能？", "简历里有没有 pmp 证书？",
                             "简历里有哪些“项目”和“技能”？"):
                with self.subTest(question=question):
                    self.assertEqual(self.submit(question=question).get_json()["data"]["status"], "ok")
            factory.reset_mock()
            for question in ("简历里有没有 A 项目？", "简历里有没有项目A？",
                             "简历里有没有公司D？", "简历里有没有「未出现的证书」？",
                             "简历里有没有 AzureX 技能？"):
                with self.subTest(question=question):
                    self.assertEqual(self.submit(question=question).get_json()["data"]["status"],
                                     "no_match")
            factory.assert_not_called()

    def test_unsupported_bullets_are_removed_and_empty_list_falls_back(self):
        from services import local_summary as summary

        hits = self.resume(["项目A", "项目B", "项目C", "教育", "技能"])
        with (patch.object(summary.IntegrationService, "search", return_value={"results": hits}),
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
              patch.object(summary, "ChatOllama") as factory):
            response = factory.return_value.invoke.return_value
            response.content = (
                "项目经历如下：\n- **项目A**（后端）\n- 项目B，负责测试\n"
                "3. 项目C 2024年\n4. 项目D：负责开发")
            result = self.submit().get_json()["data"]
            self.assertEqual(result["status"], "ok")
            for project in ("项目A", "项目B", "项目C"):
                self.assertIn(project, result["answer"])
            self.assertNotIn("项目D", str(result))

            response.content = "- 项目D：负责开发"
            result = self.submit().get_json()["data"]
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(result["answer"], "")
            self.assertEqual(len(result["excerpts"]), 5)
            self.assertNotIn("项目D", str(result))

    def test_prompt_caps_long_question_and_strips_reasoning(self):
        from services import local_summary as summary

        hits = self.resume(["项目A", "项目B", "项目C", "教育", "技能", "工作"])
        with (patch.object(summary.IntegrationService, "search", return_value={"results": hits}),
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
              patch.object(summary, "ChatOllama") as factory):
            model = factory.return_value
            model.invoke.return_value.content = (
                "<think>可能有项目D</think>\n分析：先考虑项目E\n最终答案：\n- 项目A")
            result = self.submit(question="简历里有哪些项目经历？" + "详细说明" * 150).get_json()["data"]
            self.assertEqual(result["answer"], "- 项目A")
            prompt = json.loads(model.invoke.call_args.args[0][1][1])
            self.assertLessEqual(len(prompt["问题"]), 300)
            self.assertLessEqual(sum(map(len, prompt["原文片段"].values())), 3200)

    def test_summary_uses_multiple_scoped_passages_and_releases_lease(self):
        from services import local_summary as summary

        hits = self.resume(["项目A", "项目B", "项目C", "教育", "技能"])
        with (patch.object(summary.IntegrationService, "search",
                           return_value={"results": hits[:2]}) as search,
              patch.object(summary.IntegrationService, "document_chunk_index", return_value=[]),
              patch.object(summary.IntegrationService, "document_excerpts",
                           return_value={"file_name": "简历.pdf", "status_name": "indexed",
                                         "active_version": 1, "excerpts": hits}),
              patch.object(summary, "load_settings", return_value={"provider": "ollama"}),
              patch.object(summary.Config, "OLLAMA_BASE_URL", "http://localhost:11434"),
              patch.object(summary, "ChatOllama") as factory,
              patch.object(summary.ResourceScheduler, "release",
                           wraps=summary.ResourceScheduler.release) as release):
            model = factory.return_value
            def invoke(messages, *, stream):
                self.assertFalse(stream)
                self.assertIn("weixin_model", str(summary.ResourceScheduler.status()))
                prompt = messages[1][1]
                self.assertLess(len(prompt), 3250)
                for title in ("项目A", "项目B", "项目C", "教育", "技能"):
                    self.assertIn(title, prompt)
                return type("Reply", (), {"content": "项目经历：项目A、项目B、项目C。"})()

            model.invoke.side_effect = invoke
            data = self.submit(doc_id=self.doc1.id, excerpts=["项目D"]).get_json()["data"]
            self.assertEqual(data["status"], "ok")
            self.assertEqual(len(data["excerpts"]), 5)
            self.assertEqual(len(data["sources"]), 5)
            self.assertIn("《简历.pdf》第1页", data["sources"][0])
            self.assertLessEqual(len(data["answer"]), 1000)
            for forbidden in ("doc_id", "kb_id", "chunk_id", "项目D"):
                self.assertNotIn(forbidden, str(data))
            self.assertEqual(search.call_args.kwargs["doc_ids"], [self.doc1.id])
            self.assertLessEqual(factory.call_args.kwargs["num_ctx"], 4096)
            self.assertEqual(factory.call_args.kwargs["num_predict"], 512)
            self.assertFalse(factory.call_args.kwargs["client_kwargs"]["trust_env"])
            self.assertFalse(factory.call_args.kwargs["client_kwargs"]["follow_redirects"])
            self.assertEqual(fixtures.ChatSession.query.count(), 0)
            model.invoke.assert_called_once()
            release.assert_called_once()
            model.invoke.side_effect = TimeoutError
            failed = self.submit(doc_id=self.doc1.id).get_json()["data"]
            self.assertEqual(failed["status"], "unavailable")
            self.assertEqual(len(failed["excerpts"]), 5)
            self.assertEqual(release.call_count, 2)

    def test_scheduler_timeout_returns_evidence_without_constructing_model(self):
        from services import local_summary as summary
        from services.resource_scheduler import ResourceLeaseTimeout

        hits = self.resume(["项目A", "项目B", "项目C", "教育"])
        with (patch.object(summary.IntegrationService, "search",
                           return_value={"results": hits}),
              patch.object(summary.ResourceScheduler, "acquire",
                           side_effect=ResourceLeaseTimeout("busy")) as acquire,
              patch.object(summary, "ChatOllama") as model):
            data = self.submit().get_json()["data"]
            self.assertEqual(data["status"], "unavailable")
            self.assertEqual(len(data["excerpts"]), 4)
            self.assertEqual(acquire.call_args.args[0], summary.MODEL_KIND)
            self.assertLessEqual(acquire.call_args.kwargs["wait_seconds"], 5)
            self.assertLessEqual(acquire.call_args.kwargs["ttl_seconds"], 120)
            model.assert_not_called()

    def test_nonlocal_provider_or_url_never_constructs_model(self):
        from services import local_summary as summary

        hits = self.resume(["项目A", "项目B", "项目C", "教育"])
        for provider, url in (
            ("openai", "http://localhost:11434"),
            ("ollama", "http://192.0.2.1:11434"),
            ("ollama", "http://user@localhost:11434"),
            ("ollama", "http://localhost.evil:11434"),
        ):
            with (self.subTest(provider=provider, url=url),
                  patch.object(summary.IntegrationService, "search",
                               return_value={"results": hits}),
                  patch.object(summary, "load_settings", return_value={"provider": provider}),
                  patch.object(summary.Config, "OLLAMA_BASE_URL", url),
                  patch.object(summary, "ChatOllama") as model):
                data = self.submit().get_json()["data"]
                self.assertEqual(data["status"], "unavailable")
                self.assertEqual(len(data["excerpts"]), 4)
                model.assert_not_called()

    def test_permission_and_cross_kb_document_scope(self):
        self.assertEqual(self.submit(doc_id=self.doc2.id).status_code, 403)
        client = {"name": "test-client", "token_sha256": fixtures.sha256_text(self.TOKEN_A),
                  "username": self.user.username, "kb_ids": [self.kb1.id, self.kb2.id],
                  "permissions": ["search", "ask"]}
        self.write_credentials([client])
        self.assertEqual(self.submit(doc_id=self.doc2.id).status_code, 403)
        self.write_credentials([{**client, "permissions": ["search"]}])
        denied = self.submit()
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.get_json()["data"]["error_code"], "scope_denied")

    def test_no_match_does_not_take_a_model_lease(self):
        from services import local_summary as summary

        with (patch.object(summary.IntegrationService, "search", return_value={"results": []}),
              patch.object(summary.ResourceScheduler, "acquire") as acquire,
              patch.object(summary, "ChatOllama") as model):
            self.assertEqual(self.submit().get_json()["data"], {
                "status": "no_match", "answer": "", "sources": [], "excerpts": [],
            })
            acquire.assert_not_called()
            model.assert_not_called()
