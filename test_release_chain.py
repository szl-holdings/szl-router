import copy
import unittest

from scripts.verify_release_chain import REPO, TARGET, verify


class ReleaseChainTests(unittest.TestCase):
    def setUp(self):
        self.sha, pub = "a" * 40, "b" * 40
        self.upload = dict(schema="szl.router-flagship-publication/v1", repo_id=TARGET,
                           source_repository=REPO, source_revision=self.sha, private=False,
                           published_revision=pub, observed_revision=pub, verified_files=2, restart_requested=True)
        self.wait = dict(schema="szl.hf-runtime-convergence/v1", repo_id=TARGET, status="CONVERGED",
                         observation=dict(publication_revision=pub, runtime_revision=pub, stage="RUNNING"))
        self.parity = dict(
            schema="szl.hf-publication-runtime-parity/v1", verdict="ACCEPTED",
            source=dict(repository=REPO, revision=self.sha, checkout_revision=self.sha),
            publication=dict(space=TARGET, revision=pub, revision_state="EXACT_STABLE",
                             expected_files=2, observed_files=2, files_checked=1,
                             bytes_state="ALIGNED", source_binding_state="ALIGNED", output_set_state="EXACT",
                             missing_files=[], unexpected_files=[],
                             files=[dict(path="README.md", source_sha256="c" * 64,
                                         publication_sha256="c" * 64, state="ALIGNED")]),
            deployment=dict(runtime_revision=pub),
            runtime=dict(attested_hf_revision=pub, attested_source_revision=self.sha, readiness_http_status=200),
        )

    def test_equal(self):
        result = verify(self.sha, self.upload, self.wait, self.parity)
        self.assertEqual(result["published_revision"], "b" * 40)

    def test_restart_must_be_explicitly_requested(self):
        for value in (False, 0, 1, None, "true"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    verify(self.sha, dict(self.upload, restart_requested=value), self.wait, self.parity)
        del self.upload["restart_requested"]
        with self.assertRaises(ValueError):
            verify(self.sha, self.upload, self.wait, self.parity)

    def test_all_counts_are_required_positive_integers_and_must_agree(self):
        missing = object()
        for name in ("verified_files", "expected_files", "observed_files", "files_checked"):
            for value in (missing, None, 0, -1, False, True, 2.0, "2", 3):
                with self.subTest(field=name, value=value):
                    upload, parity = copy.deepcopy((self.upload, self.parity))
                    target = upload if name == "verified_files" else parity["publication"]
                    if value is missing:
                        del target[name]
                    else:
                        target[name] = value
                    with self.assertRaises(ValueError):
                        verify(self.sha, upload, self.wait, parity)

    def test_source_files_and_generated_binding_are_both_required(self):
        for name in ("output_set_state", "bytes_state", "source_binding_state"):
            for value in (None, "MISMATCH"):
                with self.subTest(field=name, value=value):
                    parity = copy.deepcopy(self.parity)
                    if value is None:
                        del parity["publication"][name]
                    else:
                        parity["publication"][name] = value
                    with self.assertRaises(ValueError):
                        verify(self.sha, self.upload, self.wait, parity)
        self.upload["verified_files"] = 1
        self.parity["publication"].update(files=[], files_checked=0, expected_files=1, observed_files=1)
        with self.assertRaises(ValueError):
            verify(self.sha, self.upload, self.wait, self.parity)

    def test_generated_binding_cannot_also_count_as_a_source_file(self):
        self.parity["publication"]["files"][0]["path"] = "SOURCE_BINDING.json"
        with self.assertRaises(ValueError):
            verify(self.sha, self.upload, self.wait, self.parity)

    def test_coherent_null_revisions_are_not_commits(self):
        empty = "0" * 40
        for source, pub in ((empty, "b" * 40), (self.sha, empty)):
            with self.subTest(source=source, pub=pub):
                self.upload.update(source_revision=source, published_revision=pub, observed_revision=pub)
                self.wait["observation"].update(publication_revision=pub, runtime_revision=pub)
                self.parity["source"].update(revision=source, checkout_revision=source)
                self.parity["publication"]["revision"] = pub
                self.parity["deployment"]["runtime_revision"] = pub
                self.parity["runtime"].update(attested_hf_revision=pub, attested_source_revision=source)
                with self.assertRaises(ValueError):
                    verify(source, self.upload, self.wait, self.parity)

    def test_same_bytes_different_commit(self):
        self.upload.update(published_revision="c" * 40, observed_revision="c" * 40)
        with self.assertRaises(ValueError):
            verify(self.sha, self.upload, self.wait, self.parity)

    def test_each_binding_is_required(self):
        def leaves(row, keys=()):
            for key, value in row.items():
                if isinstance(value, dict):
                    yield from leaves(value, keys + (key,))
                else:
                    yield keys + (key,)
        rows = [self.upload, self.wait, self.parity]
        for n, data in enumerate(rows):
            for keys in leaves(data):
                with self.subTest(n=n, keys=keys):
                    altered = copy.deepcopy(rows)
                    row = altered[n]
                    for key in keys[:-1]:
                        row = row[key]
                    row[keys[-1]] = "f" * 40
                    with self.assertRaises(ValueError):
                        verify(self.sha, *altered)
