"""Enhanced grep functionality tests."""
import pytest
from pathlib import Path
from tool_platform.builtins.filesystem import (
    GrepInput,
    GrepOutput,
    make_filesystem_handlers,
    WorkspacePathError,
)


@pytest.fixture
def temp_workspace(tmp_path: Path) -> Path:
    """Create a temporary workspace with test files."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    
    # Create test files
    (workspace / "test1.py").write_text("hello world\nhello python\nTESTING")
    (workspace / "test2.py").write_text("goodbye world\nHELLO universe")
    (workspace / "test3.txt").write_text("some text\nmore content")
    (workspace / "subdir").mkdir()
    (workspace / "subdir" / "test4.py").write_text("hello nested\nworld nested")
    
    # Create a large file to test size limits
    large_file = workspace / "large.py"
    large_file.write_text("x" * (11 * 1024 * 1024))  # 11MB file
    
    return workspace


@pytest.mark.asyncio
async def test_grep_basic(temp_workspace: Path):
    """Test basic grep functionality."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern="hello", path="/workspace/", output_mode="files_with_matches")
    )
    
    assert "test1.py" in result.matches
    assert "subdir/test4.py" in result.matches
    assert result.count == 3  # 2 in test1.py, 1 in test4.py (test2.py has "HELLO" not "hello")


@pytest.mark.asyncio
async def test_grep_ignore_case(temp_workspace: Path):
    """Test case-insensitive grep."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    # Case-sensitive (default)
    result = await handlers["workspace.grep"](
        GrepInput(pattern="hello", path="/workspace/", output_mode="files_with_matches", ignore_case=False)
    )
    assert "test1.py" in result.matches
    assert "test2.py" not in result.matches  # "HELLO" won't match case-sensitive
    
    # Case-insensitive
    result = await handlers["workspace.grep"](
        GrepInput(pattern="hello", path="/workspace/", output_mode="files_with_matches", ignore_case=True)
    )
    assert "test1.py" in result.matches
    assert "test2.py" in result.matches  # "HELLO" will match case-insensitive


@pytest.mark.asyncio
async def test_grep_content_mode(temp_workspace: Path):
    """Test grep with content output mode."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern="hello", path="/workspace/", output_mode="content", limit=5)
    )
    
    assert result.count > 0
    assert len(result.matches) <= 5  # Respect limit
    assert any("test1.py:" in line for line in result.matches)


@pytest.mark.asyncio
async def test_grep_count_mode(temp_workspace: Path):
    """Test grep with count output mode."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern="hello", path="/workspace/", output_mode="count")
    )
    
    assert result.count == 3  # Total matches across all files (2 in test1.py, 1 in test4.py)
    assert len(result.matches) == 2  # Number of files with matches (test1.py, test4.py)


@pytest.mark.asyncio
async def test_grep_limit(temp_workspace: Path):
    """Test grep match limit."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern="hello", path="/workspace/", output_mode="content", limit=2)
    )
    
    assert len(result.matches) <= 2


@pytest.mark.asyncio
async def test_grep_file_size_limit(temp_workspace: Path):
    """Test grep file size limit."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    # With small size limit, large file should be skipped
    result = await handlers["workspace.grep"](
        GrepInput(pattern="x", path="/workspace/", output_mode="files_with_matches", max_file_size_mb=1.0)
    )
    
    assert "large.py" not in result.matches  # Should be skipped due to size


@pytest.mark.asyncio
async def test_grep_glob_filter(temp_workspace: Path):
    """Test grep with glob pattern filtering."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern="hello", path="/workspace/", output_mode="files_with_matches", glob="*.py")
    )
    
    assert "test1.py" in result.matches
    assert "subdir/test4.py" in result.matches
    assert "test3.txt" not in result.matches  # .txt files filtered out


@pytest.mark.asyncio
async def test_grep_invalid_regex(temp_workspace: Path):
    """Test grep with invalid regex pattern."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    with pytest.raises(ValueError, match="invalid regex"):
        await handlers["workspace.grep"](
            GrepInput(pattern="[invalid(", path="/workspace/", output_mode="files_with_matches")
        )


@pytest.mark.asyncio
async def test_grep_pattern_validation(temp_workspace: Path):
    """Test grep pattern field validation."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    # Empty pattern should be rejected by field validation
    with pytest.raises(Exception):  # Pydantic validation error
        GrepInput(pattern="", path="/workspace/", output_mode="files_with_matches")
    
    # Very long pattern should be rejected
    with pytest.raises(Exception):  # Pydantic validation error
        GrepInput(pattern="a" * 1001, path="/workspace/", output_mode="files_with_matches")


@pytest.mark.asyncio
async def test_grep_count_mode_optimization(temp_workspace: Path):
    """Test that count mode collects file names but respects limit on total matches."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern="hello", path="/workspace/", output_mode="count", limit=10)
    )
    
    # Count mode should return file names with matches
    assert len(result.matches) == 2  # test1.py and test4.py
    # Count should reflect total matches
    assert result.count == 3  # Total matches in workspace


@pytest.mark.asyncio
async def test_grep_path_isolation(temp_workspace: Path):
    """Test that grep respects workspace path isolation."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    # Try to escape workspace
    with pytest.raises(WorkspacePathError):
        await handlers["workspace.grep"](
            GrepInput(pattern="test", path="/../", output_mode="files_with_matches")
        )


@pytest.mark.asyncio
async def test_grep_empty_results(temp_workspace: Path):
    """Test grep with pattern that matches nothing."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern="nonexistent_pattern_xyz", path="/workspace/", output_mode="files_with_matches")
    )
    
    assert result.matches == ()
    assert result.count == 0


@pytest.mark.asyncio
async def test_grep_nonexistent_path(temp_workspace: Path):
    """Test grep with nonexistent path."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern="test", path="/workspace/nonexistent/", output_mode="files_with_matches")
    )
    
    assert result.matches == ()
    assert result.count == 0


@pytest.mark.asyncio
async def test_grep_special_regex_chars(temp_workspace: Path):
    """Test grep with special regex characters."""
    handlers = make_filesystem_handlers(temp_workspace)
    
    # Create file with special characters
    (temp_workspace / "special.py").write_text("test.case\nTEST_CASE")
    
    result = await handlers["workspace.grep"](
        GrepInput(pattern=r"test\.case", path="/workspace/", output_mode="files_with_matches")
    )
    
    assert "special.py" in result.matches