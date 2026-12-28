"""The shape of a node's free memory, read from ``/proc/buddyinfo``.

``MemAvailable`` says how much is free; on unified memory the GPU maps its
weights with large pages, and a large page needs a contiguous block under it.
These hold the reading to what the kernel actually reports.
"""

from __future__ import annotations

from spark_pulse.tools import memory_shape

MIB = 1024 * 1024

#: What 192.168.29.60 printed on 2026-11-23: 4 KiB pages, 14 orders.
SPARK = (
    "Node 0, zone      DMA     36     34     44     51     72     64     62"
    "     34     25      5      4      7      5     10\n"
    "Node 0, zone   Normal   2195   1363   1804  14409    580    259    134"
    "     65     32     30      6      3      1      6\n"
)


def test_counts_are_summed_per_order_over_every_zone():
    assert memory_shape.parse_buddyinfo(SPARK)[:4] == [2231, 1397, 1848, 14460]
    assert len(memory_shape.parse_buddyinfo(SPARK)) == 14


def test_a_line_that_does_not_parse_adds_nothing():
    text = "garbage\nNode 0, zone Normal 1 x 3\nNode 0, zone Movable 4 5\n"
    assert memory_shape.parse_buddyinfo(text) == [4, 5]


def test_contiguous_counts_only_blocks_of_two_mib_or_more():
    # 4 KiB pages: order 9 is the first 2 MiB block.
    blocks = [0] * 9 + [3, 1]
    shape = memory_shape.summarize(4096, [256] + blocks[1:])

    assert shape["free_bytes"] == 256 * 4096 + 3 * 2 * MIB + 4 * MIB
    assert shape["contiguous_bytes"] == 3 * 2 * MIB + 4 * MIB
    assert shape["largest_block_bytes"] == 4 * MIB


def test_the_page_size_decides_what_an_order_means():
    # On a 64 KiB kernel, order 5 is already 2 MiB.
    shape = memory_shape.summarize(65536, [0, 0, 0, 0, 0, 1])
    assert shape["contiguous_bytes"] == 2 * MIB
    assert shape["contiguous_percent"] == 100.0


def test_the_spark_as_read_is_not_called_fragmented():
    shape = memory_shape.summarize(4096, memory_shape.parse_buddyinfo(SPARK))
    assert shape["contiguous_percent"] == 52.0
    assert shape["largest_block_bytes"] == 32 * MIB
    assert shape["fragmented"] is False


def test_free_memory_in_small_pieces_is_fragmented():
    # 2 GiB free, all of it in 1 MiB blocks (order 8 at 4 KiB).
    shape = memory_shape.summarize(4096, [0] * 8 + [2048])
    assert shape["contiguous_bytes"] == 0
    assert shape["fragmented"] is True


def test_too_little_free_memory_says_nothing_about_its_shape():
    # 512 MiB, all small: a node whose cache holds the rest, not a shredded one.
    shape = memory_shape.summarize(4096, [0] * 8 + [512])
    assert shape["fragmented"] is False


def test_no_counts_or_no_page_size_is_no_reading():
    assert memory_shape.summarize(4096, []) is None
    assert memory_shape.summarize(0, [1, 2]) is None


def test_a_simulated_compaction_folds_small_blocks_into_large_ones():
    from spark_pulse.mock.docker import MockDockerClient, MockDockerService

    service = MockDockerService(MockDockerClient())
    result = service.compact_memory(True)

    before = memory_shape.summarize(
        result.before.page_size_bytes, list(result.before.free_blocks)
    )
    after = memory_shape.summarize(
        result.after.page_size_bytes, list(result.after.free_blocks)
    )
    assert result.compacted and result.dropped_caches
    assert after["contiguous_bytes"] > before["contiguous_bytes"]
    # Nothing is created: compaction moves free memory, it does not add any.
    assert abs(after["free_bytes"] - before["free_bytes"]) < 32 * MIB
    assert service.compactions == [True]


#: Zone Normal of a node on which an engine could not start (17.7 GB free, one
#: block of 1 MiB), beside a DMA zone that still has large blocks.
NO_UNBROKEN = (
    "Node 0, zone      DMA      0      0      0      0      0      0      0"
    "      0      0      0     40      0      0      0\n"
    "Node 0, zone   Normal  76914 110422 122007  85562  48876  23079  11310"
    "   4580      1      0      0      0      0      0\n"
)


def test_a_zone_is_read_on_its_own():
    assert memory_shape.parse_zone(NO_UNBROKEN, "Normal")[0][8] == 1
    assert memory_shape.parse_zone(NO_UNBROKEN, "DMA")[0][10] == 40
    assert memory_shape.parse_zone(NO_UNBROKEN, "Movable") == []


def test_the_sum_over_zones_hides_what_zone_normal_alone_shows():
    summed = memory_shape.summarize(4096, memory_shape.parse_buddyinfo(NO_UNBROKEN))
    normal = memory_shape.summarize_zone(
        4096, memory_shape.parse_zone(NO_UNBROKEN, "Normal")
    )
    assert normal["no_unbroken_block"] is True
    assert normal["normal_largest_block_bytes"] == MIB
    assert 17e9 < normal["normal_free_bytes"] < 18e9
    assert normal["normal_unbroken_bytes"] == MIB
    # The DMA zone's 40 blocks of 4 MiB are in the sum and not in Normal.
    assert summed["largest_block_bytes"] == 4 * MIB


def test_the_spark_as_read_has_unbroken_blocks_in_zone_normal():
    normal = memory_shape.summarize_zone(4096, memory_shape.parse_zone(SPARK, "Normal"))
    assert normal["no_unbroken_block"] is False
    assert normal["normal_unbroken_percent"] > 10


def test_each_numa_node_is_judged_by_itself():
    # One node healthy, one with nothing but 4 KiB pages: summed they look fine.
    text = (
        "Node 0, zone   Normal 0 0 0 0 0 0 0 0 0 0 0 0 0 4096\n"
        "Node 1, zone   Normal 400000 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
    )
    assert len(memory_shape.parse_zone(text, "Normal")) == 2
    normal = memory_shape.summarize_zone(4096, memory_shape.parse_zone(text, "Normal"))
    assert normal["no_unbroken_block"] is True


def test_the_minimum_free_memory_is_the_one_the_caller_sent():
    nodes = memory_shape.parse_zone(NO_UNBROKEN, "Normal")
    assert (
        memory_shape.summarize_zone(4096, nodes, 64 * 1024**3)["no_unbroken_block"]
        is False
    )
