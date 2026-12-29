# frozen_string_literal: true

# Parse the CE QA tables without evaluating examples, factories, hooks or credentials.
require 'json'
require 'prism'

def literal(node, type)
  raise 'expected a static literal' unless node.is_a?(type) && !node.unescaped.empty?

  node.unescaped
end

def value(node)
  return { symbol: literal(node, Prism::SymbolNode) } if node.is_a?(Prism::SymbolNode)

  literal(node, Prism::StringNode)
end

def hash_rows(body)
  raise 'expected one hash' unless body.size == 1 && body.first.is_a?(Prism::HashNode)

  body.first.elements.map do |entry|
    name = literal(entry.key, Prism::StringNode)
    raise 'expected named fields' unless entry.value.is_a?(Prism::HashNode)

    values = {}
    entry.value.elements.each do |field|
      key = literal(field.key, Prism::SymbolNode)
      raise 'duplicate field' if values.key?(key)

      values[key] = value(field.value)
    end
    { syntax: 'hash', row: entry.start_line, name: name, values: values }
  end
end

def pipe_rows(headers, body)
  keys = headers.map { |arg| literal(arg, Prism::SymbolNode) }
  raise 'invalid table columns' unless keys.uniq == keys && keys.shift == 'case_name'

  body.map do |entry|
    cells = []
    node = entry
    while node.is_a?(Prism::CallNode) && node.name == :| && node.block.nil? && node.arguments.arguments.one?
      cells.unshift(value(node.arguments.arguments.first))
      node = node.receiver
    end
    raise 'invalid table width' unless cells.length == keys.length

    { syntax: 'pipe', row: entry.start_line, name: literal(node, Prism::StringNode), values: keys.zip(cells).to_h }
  end
end

def statements(call)
  raise 'expected a simple block' unless call.block.is_a?(Prism::BlockNode) && !call.block.parameters

  call.block.body.body
end

def table(where, expansion)
  raise 'unexpected expansion arguments' if expansion.arguments

  body = statements(where)
  rows = where.arguments ? pipe_rows(where.arguments.arguments, body) : hash_rows(body)
  raise 'inconsistent columns' unless rows.any? && rows.first[:values].any? &&
    rows.all? { |row| row[:values].keys == rows.first[:values].keys }

  rows.map { |row| row.merge(where: where.start_line, with_them: expansion.start_line) }
end

def example(node, path, dataset = nil)
  raise 'missing example block' unless node.block.is_a?(Prism::BlockNode)

  { scoped_id: path.join(':'), title: literal(node.arguments.arguments.first, Prism::StringNode),
    line: node.start_line, dataset: dataset }
end

# The six files have one literal table apiece and exactly one it in its with_them.
# Generate ID candidates in declaration order. Python checks the full pinned ID set.
def declarations(nodes)
  nodes.reject do |node|
    raise 'indirect declaration' unless node.is_a?(Prism::CallNode) && node.receiver.nil?

    %i[using include let let! before after].include?(node.name)
  end
end

def expand(nodes, prefix)
  rows = []
  index = 0
  where = nil
  declarations(nodes).each do |node|
    raise 'unpaired table' if where && node.name != :with_them

    case node.name
    when :describe, :context
      index += 1
      rows.concat(expand(statements(node), [*prefix, index]))
    when :where
      where = node
    when :with_them
      raise 'missing table' unless where

      cases = declarations(statements(node))
      raise 'expected one example per row' unless cases.one? && cases.first.name == :it

      table(where, node).each do |data|
        index += 1
        rows << example(cases.first, [*prefix, index, 1], data)
      end
      where = nil
    when :it
      index += 1
      rows << example(node, [*prefix, index])
    else
      raise 'unrecognized group declaration'
    end
  end
  raise 'unused table' if where

  rows
end

def parse(source)
  parsed = Prism.parse(source)
  raise 'invalid spec' unless parsed.success?

  modules = parsed.value.statements.body
  raise 'expected QA module' unless modules.one? && modules.first.is_a?(Prism::ModuleNode) &&
    modules.first.constant_path.slice == 'QA'

  groups = modules.first.body.body
  raise 'expected RSpec group' unless groups.one? && groups.first.is_a?(Prism::CallNode) &&
    groups.first.receiver&.slice == 'RSpec' && groups.first.name == :describe

  expand(statements(groups.first), [1])
end

if $PROGRAM_NAME == __FILE__
  files = JSON.parse($stdin.read).transform_values { |source| parse(source) }
  puts JSON.generate(ruby: RUBY_VERSION, prism: Prism::VERSION, files: files)
end
