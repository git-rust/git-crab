# frozen_string_literal: true

dependency = './gitcrab-fixture-deliberately-missing'
begin
  require dependency
rescue LoadError => error
  raise unless error.path == dependency

  exit 43
end
