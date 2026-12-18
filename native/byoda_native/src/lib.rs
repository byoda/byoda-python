//! Merkle storage and hashing compatible with pymerkle's security prefixes.
use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use sha2::digest::{Digest, DynDigest};
use std::fs::{self, File};
use std::io::Read;
use std::path::Path;

type InclusionPath = (Vec<usize>, Vec<Vec<u8>>);
type ConsistencyPath = (Vec<usize>, Vec<usize>, Vec<Vec<u8>>);

type NodeInfo = (Vec<u8>, Option<usize>, Option<usize>, Option<usize>);

#[derive(Clone, Copy)]
enum Algorithm {
    Sha224,
    Sha256,
    Sha384,
    Sha512,
    Sha3_224,
    Sha3_256,
    Sha3_384,
    Sha3_512,
}

impl Algorithm {
    fn parse(name: &str) -> PyResult<Self> {
        match name {
            "sha224" => Ok(Self::Sha224),
            "sha256" => Ok(Self::Sha256),
            "sha384" => Ok(Self::Sha384),
            "sha512" => Ok(Self::Sha512),
            "sha3_224" => Ok(Self::Sha3_224),
            "sha3_256" => Ok(Self::Sha3_256),
            "sha3_384" => Ok(Self::Sha3_384),
            "sha3_512" => Ok(Self::Sha3_512),
            _ => Err(PyValueError::new_err(format!("{name} not supported"))),
        }
    }

    fn hasher(self) -> Box<dyn DynDigest> {
        match self {
            Self::Sha224 => Box::new(sha2::Sha224::new()),
            Self::Sha256 => Box::new(sha2::Sha256::new()),
            Self::Sha384 => Box::new(sha2::Sha384::new()),
            Self::Sha512 => Box::new(sha2::Sha512::new()),
            Self::Sha3_224 => Box::new(sha3::Sha3_224::new()),
            Self::Sha3_256 => Box::new(sha3::Sha3_256::new()),
            Self::Sha3_384 => Box::new(sha3::Sha3_384::new()),
            Self::Sha3_512 => Box::new(sha3::Sha3_512::new()),
        }
    }

    fn hash(self, parts: &[&[u8]]) -> Vec<u8> {
        let mut hasher = self.hasher();
        for part in parts {
            hasher.update(part);
        }
        hasher.finalize().to_vec()
    }
}

struct Node {
    digest: Vec<u8>,
    left: Option<usize>,
    right: Option<usize>,
    parent: Option<usize>,
    start: usize,
    width: usize,
}

/// An arena avoids reference cycles and keeps node identifiers stable on append.
#[pyclass]
pub struct MerkleTree {
    algorithm: Algorithm,
    security: bool,
    nodes: Vec<Node>,
    leaves: Vec<usize>,
    root: Option<usize>,
}

impl MerkleTree {
    fn hash_entry(&self, data: &[u8]) -> Vec<u8> {
        let prefix: &[u8] = if self.security { &[0] } else { &[] };
        self.algorithm.hash(&[prefix, data])
    }

    fn hash_pair(&self, left: &[u8], right: &[u8]) -> Vec<u8> {
        let prefix: &[u8] = if self.security { &[1] } else { &[] };
        self.algorithm.hash(&[prefix, left, right])
    }

    fn branch(&mut self, left: usize, right: usize, parent: Option<usize>) -> usize {
        let index = self.nodes.len();
        self.nodes.push(Node {
            digest: self.hash_pair(&self.nodes[left].digest, &self.nodes[right].digest),
            left: Some(left),
            right: Some(right),
            parent,
            start: self.nodes[left].start,
            width: self.nodes[left].width + self.nodes[right].width,
        });
        self.nodes[left].parent = Some(index);
        self.nodes[right].parent = Some(index);
        index
    }

    fn append_digest_inner(&mut self, digest: Vec<u8>) -> usize {
        let size = self.leaves.len();
        let tail = self.nodes.len();
        self.nodes.push(Node {
            digest,
            left: None,
            right: None,
            parent: None,
            start: size,
            width: 1,
        });
        if size == 0 {
            self.root = Some(tail);
        } else {
            let mut subroot = self.leaves[size - 1];
            for _ in 0..size.trailing_zeros() {
                subroot = self.nodes[subroot]
                    .parent
                    .expect("maximal subtree ancestor");
            }
            let parent = self.nodes[subroot].parent;
            let branch = self.branch(subroot, tail, parent);
            if let Some(mut current) = parent {
                self.nodes[current].right = Some(branch);
                loop {
                    let left = self.nodes[current].left.expect("branch left child");
                    let right = self.nodes[current].right.expect("branch right child");
                    self.nodes[current].digest =
                        self.hash_pair(&self.nodes[left].digest, &self.nodes[right].digest);
                    self.nodes[current].width = self.nodes[left].width + self.nodes[right].width;
                    match self.nodes[current].parent {
                        Some(next) => current = next,
                        None => break,
                    }
                }
            } else {
                self.root = Some(branch);
            }
        }
        self.leaves.push(tail);
        size + 1
    }

    fn range_digest(&self, start: usize, limit: usize) -> Vec<u8> {
        let width = limit - start;
        if width == 0 {
            return self.algorithm.hash(&[]);
        }
        let mut current = self.leaves[start];
        loop {
            let node = &self.nodes[current];
            if node.start == start && node.width == width {
                return node.digest.clone();
            }
            match node.parent {
                Some(parent)
                    if self.nodes[parent].start == start && self.nodes[parent].width <= width =>
                {
                    current = parent
                }
                _ => break,
            }
        }
        let split = 1usize << (usize::BITS - 1 - (width - 1).leading_zeros());
        self.hash_pair(
            &self.range_digest(start, start + split),
            &self.range_digest(start + split, limit),
        )
    }

    fn inclusion_path_inner(
        &self,
        mut start: usize,
        offset: usize,
        mut limit: usize,
        mut bit: usize,
    ) -> InclusionPath {
        let mut stack = Vec::new();
        while limit > start + 1 {
            let split = 1usize << (usize::BITS - 1 - (limit - start - 1).leading_zeros());
            if offset < start + split {
                stack.push((bit, start + split, limit));
                limit = start + split;
                bit = 0;
            } else {
                stack.push((bit, start, start + split));
                start += split;
                bit = 1;
            }
        }
        let mut rule = vec![bit];
        let mut path = vec![self.nodes[self.leaves[offset]].digest.clone()];
        while let Some((bit, start, limit)) = stack.pop() {
            rule.push(bit);
            path.push(self.range_digest(start, limit));
        }
        (rule, path)
    }

    fn consistency_path_inner(
        &self,
        mut start: usize,
        mut offset: usize,
        mut limit: usize,
        mut bit: usize,
    ) -> ConsistencyPath {
        let mut stack = Vec::new();
        while offset != limit && !(offset == 0 && limit == 1) {
            let split = 1usize << (usize::BITS - 1 - (limit - 1).leading_zeros());
            if offset < split {
                stack.push((bit, 0, start + split, start + limit));
                limit = split;
                bit = 0;
            } else {
                stack.push((bit, 1, start, start + split));
                start += split;
                offset -= split;
                limit -= split;
                bit = 1;
            }
        }
        let (mask, base) = if offset == limit {
            (1, self.range_digest(start, start + limit))
        } else {
            (0, self.nodes[self.leaves[start + offset]].digest.clone())
        };
        let mut rule = vec![bit];
        let mut subset = vec![mask];
        let mut path = vec![base];
        while let Some((bit, mask, start, limit)) = stack.pop() {
            rule.push(bit);
            subset.push(mask);
            path.push(self.range_digest(start, limit));
        }
        (rule, subset, path)
    }

    fn read_directory(&mut self, directory: &Path, blocksize: usize) -> std::io::Result<()> {
        let mut paths = fs::read_dir(directory)?
            .map(|entry| entry.map(|entry| entry.path()))
            .collect::<std::io::Result<Vec<_>>>()?;
        paths.sort_by(|left, right| left.file_name().cmp(&right.file_name()));
        let mut buffer = vec![0u8; blocksize];
        for path in paths {
            if path
                .file_name()
                .is_some_and(|name| name == "merkle-tree.json")
            {
                continue;
            }
            let mut file = File::open(path)?;
            loop {
                // Fill a block even if the OS returns a short read.
                let mut used = 0;
                while used < blocksize {
                    match file.read(&mut buffer[used..]) {
                        Ok(0) => break,
                        Ok(count) => used += count,
                        Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
                        Err(error) => return Err(error),
                    }
                }
                if used == 0 {
                    break;
                }
                self.append_digest_inner(self.hash_entry(&buffer[..used]));
            }
        }
        Ok(())
    }
}

#[pymethods]
impl MerkleTree {
    #[new]
    #[pyo3(signature = (algorithm="sha256", security=true))]
    fn new(algorithm: &str, security: bool) -> PyResult<Self> {
        Ok(Self {
            algorithm: Algorithm::parse(algorithm)?,
            security,
            nodes: Vec::new(),
            leaves: Vec::new(),
            root: None,
        })
    }

    fn append_entry(&mut self, py: Python<'_>, data: &[u8]) -> usize {
        py.detach(|| self.append_digest_inner(self.hash_entry(data)))
    }

    fn append_digest(&mut self, py: Python<'_>, digest: &[u8]) -> usize {
        py.detach(|| self.append_digest_inner(digest.to_vec()))
    }

    fn append_digests(&mut self, py: Python<'_>, digests: Vec<Vec<u8>>) {
        py.detach(|| {
            for digest in digests {
                self.append_digest_inner(digest);
            }
        });
    }

    fn append_entries(&mut self, py: Python<'_>, entries: Vec<Vec<u8>>) {
        py.detach(|| {
            for entry in entries {
                self.append_digest_inner(self.hash_entry(&entry));
            }
        });
    }

    fn inclusion_path(
        &self,
        py: Python<'_>,
        start: usize,
        offset: usize,
        limit: usize,
        bit: usize,
    ) -> PyResult<InclusionPath> {
        if start > offset || offset >= limit || limit > self.leaves.len() {
            return Err(PyValueError::new_err("invalid inclusion range"));
        }
        Ok(py.detach(|| self.inclusion_path_inner(start, offset, limit, bit)))
    }

    fn consistency_path(
        &self,
        py: Python<'_>,
        start: usize,
        offset: usize,
        limit: usize,
        bit: usize,
    ) -> PyResult<ConsistencyPath> {
        if limit == 0
            || offset > limit
            || start > self.leaves.len()
            || limit > self.leaves.len() - start
        {
            return Err(PyValueError::new_err("invalid consistency range"));
        }
        Ok(py.detach(|| self.consistency_path_inner(start, offset, limit, bit)))
    }

    fn size(&self) -> usize {
        self.leaves.len()
    }

    fn root_index(&self) -> Option<usize> {
        self.root
    }

    fn leaf_indices(&self) -> Vec<usize> {
        self.leaves.clone()
    }

    fn node(&self, index: usize) -> PyResult<NodeInfo> {
        let node = self
            .nodes
            .get(index)
            .ok_or_else(|| PyValueError::new_err("invalid node index"))?;
        Ok((node.digest.clone(), node.left, node.right, node.parent))
    }

    fn leaf<'py>(&self, py: Python<'py>, index: isize) -> PyResult<Bound<'py, PyBytes>> {
        if index < 1 || index as usize > self.leaves.len() {
            return Err(PyValueError::new_err(format!("{index} not in leaf range")));
        }
        Ok(PyBytes::new(
            py,
            &self.nodes[self.leaves[index as usize - 1]].digest,
        ))
    }

    fn root<'py>(
        &self,
        py: Python<'py>,
        start: isize,
        limit: isize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        if start < 0 || limit < start || limit as usize > self.leaves.len() {
            return Err(PyValueError::new_err("invalid leaf range"));
        }
        let digest = py.detach(|| self.range_digest(start as usize, limit as usize));
        Ok(PyBytes::new(py, &digest))
    }

    fn find(&self, py: Python<'_>, data: &[u8]) -> PyResult<usize> {
        py.detach(|| {
            let digest = self.hash_entry(data);
            self.leaves
                .iter()
                .copied()
                .find(|&index| self.nodes[index].digest == digest)
                .ok_or_else(|| PyKeyError::new_err("No node found for data"))
        })
    }

    #[staticmethod]
    #[pyo3(signature = (directory, blocksize=1048576, algorithm="sha256", security=true))]
    fn calculate(
        py: Python<'_>,
        directory: &str,
        blocksize: isize,
        algorithm: &str,
        security: bool,
    ) -> PyResult<Self> {
        if blocksize <= 0 {
            return Err(PyValueError::new_err("blocksize must be positive"));
        }
        let mut tree = Self::new(algorithm, security)?;
        py.detach(|| tree.read_directory(Path::new(directory), blocksize as usize))?;
        Ok(tree)
    }
}

#[pymodule]
fn byoda_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<MerkleTree>()?;
    Ok(())
}
