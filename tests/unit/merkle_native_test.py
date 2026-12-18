"""Compatibility checks for the native Merkle implementation."""
import hashlib
import os
import tempfile
import unittest

from pymerkle import InmemoryTree, verify_inclusion, verify_consistency
from byoda.util.merkletree import ByoMerkleTree, MERKLE_FILENAME


class TestNativeMerkle(unittest.TestCase):
    def test_native_backend(self):
        from byoda_native import MerkleTree
        self.assertIsInstance(ByoMerkleTree()._native, MerkleTree)

    def test_roots_and_proofs(self):
        algorithms = ('sha224', 'sha256', 'sha384', 'sha512',
                      'sha3_224', 'sha3_256', 'sha3_384', 'sha3_512')
        for algorithm in algorithms:
            for disabled in (False, True):
                with self.subTest(algorithm=algorithm, disabled=disabled):
                    tree = ByoMerkleTree(algorithm=algorithm,
                                         disable_security=disabled)
                    reference = InmemoryTree(algorithm=algorithm,
                                             disable_security=disabled)
                    self.assertEqual(
                        tree.get_state(), hashlib.new(algorithm).digest()
                    )
                    for i in range(33):
                        entry = f'entry-{i}'.encode()
                        self.assertEqual(
                            tree.append_entry(entry),
                            reference.append_entry(entry)
                        )
                        self.assertEqual(
                            tree.get_state(), reference.get_state()
                        )
                    for size in range(1, 34):
                        self.assertEqual(
                            tree.get_state(size), reference.get_state(size)
                        )
                        for index in range(1, size + 1):
                            proof = tree.prove_inclusion(index, size)
                            self.assertEqual(
                                proof.serialize(),
                                reference.prove_inclusion(
                                    index, size
                                ).serialize()
                            )
                            verify_inclusion(
                                tree.get_leaf(index), tree.get_state(size),
                                proof
                            )
                        for prior in range(1, size + 1):
                            proof = tree.prove_consistency(prior, size)
                            self.assertEqual(
                                proof.serialize(),
                                reference.prove_consistency(
                                    prior, size
                                ).serialize()
                            )
                            verify_consistency(
                                tree.get_state(prior), tree.get_state(size),
                                proof
                            )
                    self.assertEqual(
                        tree.find(b'entry-3').digest, tree.get_leaf(4)
                    )

    def test_files_and_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            files = [('z', b'abcdefg'), ('a', b'12345'), ('empty', b'')]
            for name, data in files:
                with open(os.path.join(directory, name), 'wb') as stream:
                    stream.write(data)
            with open(os.path.join(directory, MERKLE_FILENAME), 'w') as stream:
                stream.write('ignored')
            reference = ByoMerkleTree.init_from_entries(
                [b'123', b'45', b'abc', b'def', b'g']
            )
            tree = ByoMerkleTree.calculate(directory, blocksize=3)
            self.assertEqual(tree.get_state(), reference.get_state())
            self.assertEqual(tree.get_size(), 5)
            tree.save(directory)
            loaded = ByoMerkleTree.load_from_file(directory)
            self.assertEqual(loaded.digests_as_json(), tree.digests_as_json())
            self.assertEqual(loaded.get_state(), tree.get_state())
            tree.append_entry(b'next')
            self.assertEqual(tree.get_size(), 6)

    def test_nodes_and_errors(self):
        tree = ByoMerkleTree.init_from_entries([b'a', b'b', b'c'])
        first = tree.leaves[0]
        self.assertIs(first.parent.left, first)
        self.assertTrue(first.is_leaf())
        self.assertTrue(tree.root.is_root())
        self.assertIn(tree.root.digest.hex()[:8], str(tree))
        tree.append_entry(b'd')
        self.assertIs(first, tree.leaves[0])
        with self.assertRaises(KeyError):
            tree.find(b'absent')
        with self.assertRaises(TypeError):
            tree.find('not bytes')
        for index in (0, -1, 5):
            with self.assertRaises(ValueError):
                tree.get_leaf(index)
        for size in (-1, 5):
            with self.assertRaises(ValueError):
                tree.get_state(size)
        with tempfile.TemporaryDirectory() as directory:
            for blocksize in (0, -1):
                with self.assertRaises(ValueError):
                    ByoMerkleTree.calculate(directory, blocksize=blocksize)
            with self.assertRaises(OSError):
                ByoMerkleTree.load_from_file(directory)
        with self.assertRaises(OSError):
            ByoMerkleTree.calculate('/nonexistent/byoda-merkle')


if __name__ == '__main__':
    unittest.main()
