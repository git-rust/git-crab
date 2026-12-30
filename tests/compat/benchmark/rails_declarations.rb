# frozen_string_literal: true

require 'json'
require 'prism'

class Sites
  GROUPS = %i[describe context feature example_group xdescribe xcontext fdescribe fcontext].freeze
  SHARED = %i[shared_examples shared_examples_for shared_context].freeze
  EXAMPLES = %i[it specify example scenario its xit xspecify xexample xscenario fit fspecify fexample fscenario].freeze
  INCLUDES = %i[include_examples include_context it_behaves_like it_should_behave_like].freeze
  DEFINITIONS = (GROUPS + SHARED).freeze
  CONTAINERS = (DEFINITIONS + INCLUDES).freeze
  CALLS = (CONTAINERS + EXAMPLES).freeze

  def read(source)
    parsed = Prism.parse(source)
    raise 'invalid Ruby source' unless parsed.success?

    @sites = []
    visit(parsed.value, 0, false)
    @sites
  end

  def declaration?(node, parent)
    return false unless node.is_a?(Prism::CallNode) && node.message_loc
    return false unless CALLS.include?(node.name)
    return false if node.receiver && !%w[RSpec ::RSpec].include?(node.receiver.slice)

    name = node.name
    block = node.block.is_a?(Prism::BlockNode)
    return block if DEFINITIONS.include?(name)
    return false if parent.zero?

    (EXAMPLES.include?(name) && (block || node.arguments)) || (INCLUDES.include?(name) && node.arguments)
  end

  def visit(node, parent, dynamic)
    return if node.nil? || node.is_a?(Prism::DefNode)
    if node.is_a?(Prism::ClassNode) || node.is_a?(Prism::ModuleNode) || node.is_a?(Prism::SingletonClassNode)
      visit(node.body, 0, dynamic)
      return
    end

    if declaration?(node, parent)
      at = node.message_loc
      block = node.block.is_a?(Prism::BlockNode)
      @sites << [at.start_line, at.start_column + 1, node.name.to_s, parent, block, dynamic]
      visit(node.block.body, @sites.size, dynamic) if block && CONTAINERS.include?(node.name)
    else
      nested = dynamic || node.is_a?(Prism::BlockNode)
      node.compact_child_nodes.each { |child| visit(child, parent, nested) }
    end
  end
end

raise 'expected Ruby 3.4' unless RUBY_VERSION.start_with?('3.4.')

puts JSON.generate([RUBY_VERSION, Prism::VERSION])
reader = Sites.new
control = <<~'SPEC'
  module Nested
    RSpec.describe X do
      # it 'comment'
      let(:label) { "it 'string'" }
      def helper
        it('method') {}
      end
      it('pending')
      2.times { specify { raise } }
      it_behaves_like('reader') { context('nested') { xit {} } }
    end
  end
  RSpec.shared_examples('reader') { other.it {}; it { raise } }
SPEC
expected = [
  [2, 9, 'describe', 0, true, false], [8, 5, 'it', 1, false, false],
  [9, 15, 'specify', 1, true, true], [10, 5, 'it_behaves_like', 1, true, false],
  [10, 33, 'context', 4, true, false], [10, 53, 'xit', 5, true, false],
  [13, 7, 'shared_examples', 0, true, false], [13, 48, 'it', 7, true, false]
]
raise 'unexpected RSpec syntax tree' unless reader.read(control) == expected

STDIN.each_line do |line|
  blob, source = JSON.parse(line)
  puts JSON.generate([blob, reader.read(source)])
end
